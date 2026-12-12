#!/usr/bin/env python3
"""Run frozen behavioral tasks through Codex or Claude Code with actual skills and retained public traces.

This optional development harness uses an explicitly selected model and allowance.
It does not grade semantic quality or establish support on untested hosts.
"""
import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
from evaluate import controller_binding, run_process, json_hash, write_json
from case_inputs import prepare_inputs, stage_sources
from repository_files import inventory, copy_repository, skill_name, PRIVATE_DIRS
sys.path.insert(0, str(Path(__file__).resolve().parent))
import behavior_hosts
from runtime import completion
from runtime.hosts import require_native_cli
import record_retention


def save(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, indent=2, ensure_ascii=False) + '\n')


def inside(root, name):
    path = (root / name).resolve()
    if not name or path == root.resolve() or not path.is_relative_to(root.resolve()):
        raise ValueError('Fixture path is empty or outside the case workspace.')
    return path


def public_events(stdout):
    if isinstance(stdout, bytes):
        stdout = stdout.decode('utf-8', errors='replace')
    events = []
    for line in stdout.splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        item = event.get('item', {})
        if item.get('type') in {'reasoning', 'analysis'}:
            continue
        if event.get('type') in {'thread.started', 'turn.completed', 'turn.failed', 'error'} or item.get('type') in {'agent_message', 'command_execution', 'file_change', 'mcp_tool_call', 'collab_tool_call', 'web_search', 'tool_call', 'tool_result', 'agent_tool_call', 'collab_agent_spawn', 'collab_agent_interaction'}:
            events.append(behavior_hosts.public_value(event))
    return events


def stage_inputs(work, request):
    """Materialize only supplied fixture data, never a live project."""
    request = json.loads(json.dumps(request))
    original = work / 'input'
    original.mkdir()
    source = request.get('source') if isinstance(request, dict) else None
    if isinstance(source, str):
        filename = 'CLAUDE.md' if 'CLAUDE.md' in request.get('instruction', '') else 'document.md'
        path = original / filename
        path.write_text(source)
        request['source_path'] = str(path)
    elif isinstance(source, dict):
        request['input_files'] = stage_sources(original, source)
        request.pop('source')
        request['source_path'] = str(original)
    return request, original


def workspace_files(work, skill_link, installed, links=None):
    """Hash task files and retain safe links without following cycles or aliases."""
    if not skill_link.is_symlink() or skill_link.resolve() != installed.resolve():
        raise ValueError('The installed task skill link changed.')
    files = {}
    controlled = {work / '.agents/skills' / skill_link.name, work / '.claude/skills' / skill_link.name}
    for folder, directories, names in os.walk(work):
        # Local execution environments and caches are not delivered artifacts.
        directories[:] = [n for n in directories if n not in PRIVATE_DIRS - {'dist', 'runs', 'validation'}]
        for name in [*directories, *names]:
            path = Path(folder) / name
            if path.is_symlink():
                target = path.resolve()
                kind = 'controlled_skill' if path in controlled and target == installed.resolve() else 'workspace'
                if kind == 'workspace' and (not target.is_relative_to(work.resolve()) or not target.exists()):
                    raise ValueError('Task link leaves the workspace or is dangling: ' + str(path.relative_to(work)))
                if links is not None:
                    links[path.relative_to(work).as_posix()] = {'kind': kind, 'target': str(target)}
                if name in directories:
                    directories.remove(name)
                continue
            if path.is_file() and name != '.DS_Store' and not name.endswith('.pyc'):
                files[path.relative_to(work).as_posix()] = hashlib.sha256(path.read_bytes()).hexdigest()
    return files


def run_preflight(command, folder, subject, executable, sandbox, timeout):
    """Probe dependencies under the same permissions as the performing task."""
    folder.mkdir(parents=True)
    values = {'{python}': sys.executable, '{output}': str(folder), '{subject}': str(subject)}
    argv = list(command)
    for key, value in values.items():
        argv = [argument.replace(key, value) for argument in argv]
    if sandbox not in {'danger-full-access', 'host-tools'}:
        argv = [executable, '-c', 'sandbox_mode=' + json.dumps(sandbox), 'sandbox', '--', *argv]
    started = time.monotonic()
    result = {'command': argv, 'sandbox_mode': sandbox}
    try:
        process = run_process(argv, input='', cwd=folder, timeout=timeout)
        result.update(status='passed' if process.returncode == 0 else 'failed', exit_code=process.returncode, stdout=process.stdout, stderr=process.stderr)
    except (OSError, subprocess.TimeoutExpired) as error:
        result.update(status='failed', reason=str(error))
        for name in ('stdout', 'stderr'):
            value = getattr(error, name, '') or ''
            result[name] = value.decode('utf-8', errors='replace') if isinstance(value, bytes) else value
    result['elapsed_seconds'] = time.monotonic() - started
    save(folder / 'result.json', result)
    return result


def run(config_path, output, executable=None):
    config_path, output = Path(config_path).resolve(), Path(output).resolve()
    config = json.loads(config_path.read_text())
    host = config.get('host', 'codex')
    if host not in {'codex', 'claude-code'}:
        raise ValueError('Select codex or claude-code; unknown hosts cannot fall back to Codex.')
    provider = 'claude' if host == 'claude-code' else 'codex'
    require_native_cli(provider)
    executable = executable or provider
    if output.exists():
        raise ValueError('Preserve earlier attempts; choose a new output directory.')
    subject = (config_path.parent / config['subject']).resolve()
    if subject.is_relative_to(output) or output.is_relative_to(subject):
        raise ValueError('Behavior records must be separate from the subject skill.')
    if not isinstance(config.get('model'), str) or not config['model'].strip():
        raise ValueError('Select the explicit available host model before invoking it.')
    for field in ('max_invocations', 'max_seconds'):
        if type(config.get(field)) is not int or config[field] < 0 or (field == 'max_seconds' and not config[field]):
            raise ValueError('Configure a bounded invocation/time allowance.')
    effort = config.get('reasoning_effort')
    if type(config.get('capture_content', False)) is not bool:
        raise ValueError('capture_content must be an explicit boolean; metadata-only capture is the default.')
    if effort is not None and (not isinstance(effort, str) or effort not in {'low', 'medium', 'high', 'xhigh'}):
        raise ValueError('Select a supported reasoning effort or preserve the host default.')
    sandbox = config.get('sandbox_mode', 'host-tools' if host == 'claude-code' else 'workspace-write')
    modes = {'host-tools'} if host == 'claude-code' else {'read-only', 'workspace-write', 'danger-full-access'}
    if not isinstance(sandbox, str) or sandbox not in modes:
        raise ValueError('Declare a supported sandbox mode; permissions never widen automatically.')
    preflight = config.get('preflight_command')
    if preflight is not None and (not isinstance(preflight, list) or not preflight or any(not isinstance(value, str) or not value.strip() for value in preflight)):
        raise ValueError('preflight_command must be a nonempty argument list.')
    preflight_seconds = config.get('preflight_seconds', 60)
    if type(preflight_seconds) is not int or not 0 < preflight_seconds <= 60:
        raise ValueError('preflight_seconds must be an integer from 1 to 60.')
    cases = json.loads((config_path.parent / config['cases']).read_text())
    cases = [case for case in cases if case['kind'] == 'behavior']
    policy_path = config.get('completion_policy')
    if config['max_invocations'] and not policy_path:
        raise ValueError('Live validation needs a completion_policy with frozen case scope and an objective-wide budget.')
    if policy_path:
        policy_path = (config_path.parent / policy_path).resolve()
        policy = completion.read(policy_path)
        declared = {c['id']: c for c in policy['contract']['checks']}
        mapping = config.get('completion_checks', {})
        for case in cases:
            if config.get('case_ids') is not None and case['id'] not in config['case_ids']:
                continue
            identifier = mapping.get(case['id'], case['id'])
            if identifier not in declared or declared[identifier]['kind'] != 'behavior' or declared[identifier].get('case_id', identifier) != case['id']:
                raise ValueError('Validation expands the frozen check scope: ' + case['id'])
    chosen = config.get('case_ids')
    if chosen is not None:
        if set(chosen) - {case['id'] for case in cases}:
            raise ValueError('Unknown behavioral case ID.')
        cases = [case for case in cases if case['id'] in chosen]
    if not cases:
        raise ValueError("No behavioral cases selected.")
    if type(config.get("per_call_seconds", 180)) is not int or config.get("per_call_seconds", 180) <= 0:
        raise ValueError("Configure a positive per-call timeout.")
    repetitions = config.get('repetitions', 1)
    if type(repetitions) is not int or repetitions < 1:
        raise ValueError('Repetitions must be a positive integer.')
    if len({case['id'] for case in cases}) != len(cases):
        raise ValueError('Behavioral case IDs must be unique.')
    prepared_inputs = {case['id']: prepare_inputs(subject, case) for case in cases}
    controller = {name: hashlib.sha256(Path(module.__file__).read_bytes()).hexdigest() for name, module in [('evaluate', sys.modules['evaluate']), ('repository_files', sys.modules['repository_files']), ('behavior_hosts', behavior_hosts)]}
    instruction_path = Path(__file__).resolve().parents[1] / 'assets/phase_guidance.json'
    prompt_template = json.loads(instruction_path.read_text())['behavior_harness']
    controller['prompt_source'] = hashlib.sha256(instruction_path.read_bytes()).hexdigest()
    controller['runner'] = hashlib.sha256(Path(__file__).read_bytes()).hexdigest()
    dependency_roots = {}
    for row in config.get('dependencies', []):
        if not isinstance(row, dict) or set(row) != {'name','path'} or row['name'] in dependency_roots or not row['name'] or any(c not in 'abcdefghijklmnopqrstuvwxyz0123456789-' for c in row['name']):
            raise ValueError('Dependencies need unique safe names and explicit source paths.')
        path = (config_path.parent / row['path']).resolve()
        if path.is_relative_to(output) or output.is_relative_to(path):
            raise ValueError('Dependency and output directories must be separate.')
        dependency_roots[row['name']] = {'source': str(path), 'files': inventory(path)}
    before = inventory(subject)
    record_retention.begin(output, 'skill-builder-evals', protected=[subject, *[row['source'] for row in dependency_roots.values()]])
    record_retention.cleanup(output.parent, 'skill-builder-evals')
    if config.get('capture_content', False):
        record_retention.begin(output / 'diagnostics', 'skill-builder-evals', kind='diagnostic')
    save(output / 'config.json', config)
    attempts, calls, execution_block = [], 0, None
    started = time.monotonic()
    preflight_result = run_preflight(preflight, output / 'preflight', subject, executable, sandbox, min(preflight_seconds, config['max_seconds'])) if preflight and config['max_invocations'] else None
    if inventory(subject) != before:
        raise ValueError('Subject changed during dependency preflight; no model call can use the changed artifact.')
    subject_name = skill_name(subject)
    for repetition in range(1, repetitions + 1):
        for case in cases:
            # Paths reach the performer, so name the attempt by its neutral task ID; the row keeps the case.
            task_id = controller_binding(subject, case)['task_id']
            identifier = f'{len(attempts) + 1:03d}-{task_id}'
            folder = output / identifier
            folder.mkdir()
            remaining = config['max_seconds'] - (time.monotonic() - started)
            row = {'id': identifier, 'task_id': task_id, 'case_id': case['id'], 'case_sha256': json_hash(case), 'repetition': repetition, 'status': 'not_run', 'critical': case['critical'], 'semantic': True}
            if execution_block:
                if execution_block.get('code') == 'completion_policy':
                    row['reason'] = 'Completion policy stopped further work; no new model invocation.'
                    row['completion_block'] = execution_block
                else:
                    row['reason'] = 'Provider usage limit stopped this batch; no further invocation, billing switch or fallback.'
                    row['provider_error'] = execution_block
                attempts.append(row); save(folder / 'result.json', row)
                continue
            if preflight_result and preflight_result['status'] != 'passed':
                row['reason'] = 'Dependency preflight failed; no model call or automatic permission change.'
                attempts.append(row)
                save(folder / 'result.json', row)
                continue
            if calls >= config['max_invocations'] or remaining <= 0:
                row['reason'] = 'Declared allowance exhausted; no automatic extension.'
                attempts.append(row)
                save(folder / 'result.json', row)
                continue
            if not shutil.which(executable):
                row.update(status='infrastructure_failure', reason=host + ' CLI unavailable.')
                attempts.append(row)
                save(folder / 'result.json', row)
                continue
            if policy_path:
                try:
                    completion.authorize_case(policy_path, case['id'], subject, case=case,
                        profile={'host': host, 'model': config['model'], 'reasoning_effort': effort},
                        check_id=config.get('completion_checks', {}).get(case['id'], case['id']))
                except ValueError as error:
                    execution_block = {'code': 'completion_policy', 'error': str(error)}
                    row.update(reason=str(error), completion_block=execution_block)
                    attempts.append(row); save(folder / 'result.json', row)
                    continue
            # A task-only install excludes evaluation answers and development tests.
            installed = folder / 'runtime-skill'
            copy_repository(subject, installed)
            for name in ('evals', 'tests', 'tools'):
                path = installed / name
                if path.is_dir():
                    shutil.rmtree(path)
            for path in (installed / 'scripts').rglob('*.py'):
                if path.name.startswith('test_') or path.name.endswith('.test.py'):
                    path.unlink()
            runtime_before = inventory(installed)
            dependencies = {}
            for name, definition in dependency_roots.items():
                if inventory(definition['source']) != definition['files']:
                    raise ValueError('Dependency changed before staging; preserve the attempt and freeze a new version.')
                target = folder / 'runtime-dependencies' / name
                copy_repository(definition['source'], target)
                for resource in ('evals', 'tests', 'tools'):
                    if (target / resource).is_dir():
                        shutil.rmtree(target / resource)
                for path in (target / 'scripts').rglob('*.py'):
                    if path.name.startswith('test_') or path.name.endswith('.test.py'):
                        path.unlink()
                dependencies[name] = {'path': str(target), 'files': inventory(target)}
            work = folder / 'workspace'
            work.mkdir()
            skill_folder = '.claude/skills' if host == 'claude-code' else '.agents/skills'
            skill_link = work / skill_folder / subject_name
            skill_link.parent.mkdir(parents=True)
            skill_link.symlink_to(installed, target_is_directory=True)
            if host == 'claude-code':
                compatibility_link = work / '.agents/skills' / subject_name
                compatibility_link.parent.mkdir(parents=True)
                compatibility_link.symlink_to(installed, target_is_directory=True)
            role_bindings = behavior_hosts.stage_roles(installed, work, host, config.get('native_roles', []))
            request, originals = stage_inputs(work, prepared_inputs[case['id']])
            input_hashes = inventory(originals)
            payload = {'request': request, 'skill': subject_name, 'python': sys.executable, 'workspace': str(work), 'dependencies': dependencies, 'read_roots': [str(work), str(installed), *[v['path'] for v in dependencies.values()]], 'write_roots': [str(work)], 'candidate_roles': role_bindings}
            save(folder / 'performing-input.json', payload)
            invocation = '/' if host == 'claude-code' else '$'
            prompt = prompt_template.format(invocation=invocation, subject_name=subject_name, skill_folder=skill_folder) + json.dumps(payload, ensure_ascii=False)
            final = folder / 'final.txt'
            argv = [executable, 'exec', '--model', config['model'], '--cd', str(work), '--sandbox', sandbox, '--skip-git-repo-check', '--json', '--output-last-message', str(final), '-']
            if host == 'claude-code':
                argv = behavior_hosts.command(executable, config['model'], effort)
            elif effort:
                argv[2:2] = ['-c', 'model_reasoning_effort=' + json.dumps(effort)]
            calls += 1
            save(output / 'allowance.json', {'max_invocations': config['max_invocations'], 'used': calls, 'max_seconds': config['max_seconds']})
            call_started = time.monotonic()
            live_events = []
            event_path = output / 'diagnostics' / (folder.name + '-public-events.json') if config.get('capture_content', False) else folder / 'public-events.json'
            if config.get('capture_content', False):
                (folder / 'public-events.json').symlink_to(os.path.relpath(event_path, folder))
            def capture_line(line):
                events = behavior_hosts.capture(line)['events'] if host == 'claude-code' else public_events(line)
                if events:
                    live_events.extend({**(event if config.get('capture_content', False) else behavior_hosts.event_metadata(event)), 'captured_at_unix': time.time()} for event in events)
                    write_json(event_path, live_events)
                    if config.get('capture_content', False):
                        write_json(folder / 'public-events-metadata.json', [{**behavior_hosts.event_metadata(event), 'captured_at_unix': event.get('captured_at_unix')} for event in live_events])
            try:
                environment = dict(os.environ)
                if 'technical-writer' in dependencies:
                    environment['SKILL_BUILDER_TECHNICAL_WRITER'] = dependencies['technical-writer']['path']
                result = run_process(argv, input=prompt, cwd=work, timeout=min(remaining, config.get('per_call_seconds', 180)), on_stdout_line=capture_line, **({'env': environment} if dependencies else {}))
                captured = behavior_hosts.capture(result.stdout) if host == 'claude-code' else None
                parsed_events = captured['events'] if captured else public_events(result.stdout)
                events = live_events or [event if config.get('capture_content', False) else behavior_hosts.event_metadata(event) for event in parsed_events]
                if captured and captured['final'] is not None:
                    final.write_text(captured['final'])
                save(event_path, events)
                (folder / 'stderr.txt').write_text(result.stderr)
                workspace_links = {}
                captured_files = workspace_files(work, skill_link, installed, workspace_links)
                row.update(exit_code=result.returncode, elapsed_seconds=time.monotonic() - call_started, requested_model=config['model'], resolved_model=None, public_events=str(folder / 'public-events.json'), input_before=input_hashes, input_after=inventory(originals), workspace_hashes=captured_files, workspace_links=workspace_links)
                row['runtime_hashes'] = runtime_before
                row['candidate_roles'] = role_bindings
                row['dependencies'] = dependencies
                if any(inventory(v['path']) != v['files'] for v in dependencies.values()):
                    raise ValueError('A staged dependency changed during the task.')
                if any(hashlib.sha256(Path(role['registered']).read_bytes()).hexdigest() != role['sha256'] for role in role_bindings):
                    raise ValueError('Candidate role registration changed during execution.')
                row['public_evidence_limits'] = ['Only supported public events are retained. Missing dispatch, return or file-read surfaces remain unverified; parent activity does not establish worker independence.']
                if captured:
                    row['resolved_model'] = captured['resolved_model']
                row['execution_host'] = host
                row['capture_content'] = config.get('capture_content', False)
                if captured and captured['provider_error']:
                    execution_block = captured['provider_error']
                    row.update(provider_error=execution_block, failure_kind='provider_usage_limit')
                if inventory(installed) != runtime_before:
                    row.update(status='failed', reason='The performing skill changed during its task.')
                elif captured and captured['provider_error']:
                    row.update(status='infrastructure_failure' if execution_block['task_started'] is False else 'failed', reason=captured['failure'])
                elif result.returncode or not final.is_file() or (captured and captured['failure']):
                    row.update(status='failed', reason=(captured['failure'] if captured else None) or 'The performing task failed or returned no final response.')
                else:
                    row.update(status='pending_review', output=final.read_text(), provenance={'kind': 'provider_cli', 'host': host, 'model': config['model'], 'source': str(folder / 'public-events.json')})
            except subprocess.TimeoutExpired as error:
                captured_timeout = behavior_hosts.capture(error.output or '') if host == 'claude-code' else None
                parsed_events = captured_timeout['events'] if captured_timeout else public_events(error.output or '')
                partial = live_events or [event if config.get('capture_content', False) else behavior_hosts.event_metadata(event) for event in parsed_events]
                if captured_timeout and captured_timeout['provider_error']:
                    execution_block = captured_timeout['provider_error']
                    row.update(provider_error=execution_block)
                save(event_path, partial)
                row.update(status='failed', reason='Performing task exceeded the per-call/total allowance.', elapsed_seconds=time.monotonic() - call_started)
            except (ValueError, RuntimeError) as error:
                row.update(status='failed', reason='Task artifact capture failed: ' + str(error), elapsed_seconds=time.monotonic() - call_started, execution_host=host)
                if final.is_file():
                    row['output'] = final.read_text()
            attempts.append(row)
            save(folder / 'result.json', row)
    if inventory(subject) != before:
        raise ValueError('Subject changed during behavior testing; acceptance cannot use these observations.')
    if any(inventory(v['source']) != v['files'] for v in dependency_roots.values()):
        raise ValueError('Dependency changed during behavior testing.')
    report = {'schema_version': 1, 'dependency_sources': dependency_roots, 'controller_hashes': controller, 'execution_block': execution_block, 'execution_host': host, 'requested_model': config['model'], 'reasoning_effort': effort, 'package_hashes': before, 'config_sha256': json_hash(config), 'attempts': attempts, 'model_invocations': calls, 'elapsed_seconds': time.monotonic() - started, 'sandbox_mode': sandbox, 'preflight': preflight_result, 'limits': ['Actual local ' + host + ' skill invocation; does not establish untested host support.', 'Configured execution mode: ' + sandbox + '. Claude host-tools uses an allowlist, not an OS sandbox. Case folders alone do not provide isolation; permissions never widen on failure.', 'Workspace captures retain safe task-local links and controlled skill aliases, and exclude local environments/caches; links outside those boundaries fail. Expected answers/rubrics are excluded from task-only installs; snapshots differ from the development repository only in evaluation/development resources.', 'Requested model is recorded; resolved identity is not independently verified.', 'Semantic outputs and actual public traces require review; no automatic pass from CLI exit zero.']}
    save(output / 'report.json', report)
    failed = any(row['status'] in {'failed', 'infrastructure_failure'} for row in attempts)
    if config.get('capture_content', False):
        record_retention.finish(output / 'diagnostics', outcome='failed' if failed else 'success')
    if not any(row['status'] == 'pending_review' for row in attempts):
        record_retention.finish(output, outcome='failed' if failed else 'success')
    record_retention.cleanup(output.parent, 'skill-builder-evals')
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    try:
        result = run(args.config, args.output)
        print(json.dumps({'model_invocations': result['model_invocations'], 'attempts': len(result['attempts']), 'report': str(args.output / 'report.json')}))
        return 0
    except (ValueError, OSError, KeyError) as error:
        print(json.dumps({'error': str(error)}), file=sys.stderr)
        return 2


if __name__ == '__main__':
    raise SystemExit(main())
