"""Disposable fork-only runner. Never modifies stock gates or their JSON reports."""
from pathlib import Path, PurePosixPath
import fnmatch, hashlib, io, json, os, re, shutil, subprocess, sys, tarfile, time, zipfile

ROOT = Path(os.environ['GITHUB_WORKSPACE'])
OUT = Path(os.environ['RUNNER_TEMP']) / 'tsc-ts-02-results'
BASE = '835cf155521789f21bb62ece7165b07feaea7bef'
CAND = 'f6bd207df37d7703d9ff53696b3f891106140dab'
FORK = 'MathurAditya724/scriptc'
MEASUREMENT_RUN = 48182946363
MEASUREMENT_WORKFLOW_SHA = '9458bbc9fa11725085bf71fd7417cb74059969d1'
RUN, JOB, ARTIFACT = 48177276094, 147871172341, 16226338507
ZIP_SHA = 'f3a578739ef5e34ea26447d8d361e173ac2a886d1ee00e1e7667b02931569805'
# Only these pnpm-generated installation metadata files differ across hosted installs.
# Their hashes remain in the complete per-job before/after seals.
INSTALL_METADATA = {'node_modules/.modules.yaml', 'node_modules/.pnpm-workspace-state-v1.json'}
SELECTION_SHA = {'corpus': '0195b0ccdf96b298af5c734cbda6e7627b2716d1366b9b6d68c19b23bba41470', 'timing': '86cac1254596e2a9ef262f5a3476f97a12695da9af79dd1c6cd983d77dea92d6'}
ENV = {k: os.environ[k] for k in ['PATH', 'HOME', 'TMPDIR', 'LANG', 'LC_ALL', 'LLVM_DIR', 'LD_LIBRARY_PATH'] if k in os.environ}
ENV.update(CI='1', SCRIPTC_NO_CACHE='1', NO_COLOR='1')
NATIVE = ['.node-version', 'scripts/toolchain.sha256', '.github/actions/native-packages/action.yml', '.github/actions/llvm-linux/action.yml', '.github/actions/zig/action.yml', 'native/llvm-codegen/**', 'packages/llvm-*/package.json', 'packages/llvm-*/scripts/**', 'packages/runtime/package.json', 'packages/runtime/LICENSE', 'packages/runtime/src/**', 'packages/runtime/vendor/**', 'packages/runtime-*/package.json', 'packages/runtime-*/scripts/**', 'packages/runtime-*/*.mjs', 'packages/runtime-*/*.h', 'packages/runtime-pack-common/profiles/**']
sha = lambda data: hashlib.sha256(data).hexdigest()

def save(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, indent=2) + '\n')

def output(args, cwd=ROOT):
    return subprocess.check_output([str(x) for x in args], cwd=cwd, env=ENV, text=True).strip()

def execute(args, path, cwd=ROOT):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open('w') as log:
        return subprocess.run([str(x) for x in args], cwd=cwd, env=ENV, stdout=log, stderr=subprocess.STDOUT).returncode

def gh(path):
    flags = ['--allow-escape-sequences'] if '--allow-escape-sequences' in output(['gh', 'api', '--help']) else []
    return subprocess.check_output(['gh', 'api', *flags, f'repos/{FORK}/{path}'], env=os.environ.copy())

def assert_report_revision(revision, expected):
    assert isinstance(revision, str) and re.fullmatch(r'[0-9a-f]{7,40}', revision) and expected.startswith(revision), revision

def assert_measurement_metadata(run, jobs):
    assert run['id'] == MEASUREMENT_RUN and run['head_sha'] == MEASUREMENT_WORKFLOW_SHA
    assert run['head_branch'] == 'codex/validate-tsc-ts-02' and run['event'] == 'workflow_dispatch'
    assert run['repository']['full_name'].lower() == FORK.lower() and run['status'] == 'completed' and run['run_attempt'] == 1
    expected = {f'corpus ({i})' for i in range(1, 17)} | {'timing'}
    selected = [job for job in jobs['jobs'] if job['name'] in expected]
    assert jobs['total_count'] == len(jobs['jobs']) and len(selected) == len(expected)
    assert {job['name'] for job in selected} == expected
    assert all(job['run_id'] == MEASUREMENT_RUN and job['status'] == 'completed' and job['conclusion'] == 'success' for job in selected)

def cross_job_tree(tree):
    assert INSTALL_METADATA <= tree['files'].keys()
    return {**{key: tree[key] for key in ['head', 'resolvedCompiler', 'stableSourceDistNativeSha256']},
            'fileMapSha256ExceptInstallMetadata': sha(json.dumps({path: digest for path, digest in tree['files'].items() if path not in INSTALL_METADATA}, sort_keys=True).encode()),
            'allSymlinksSha256': sha(json.dumps(tree['symlinks'], sort_keys=True).encode())}

def heads():
    result = {name: output(['git', 'rev-parse', 'HEAD'], ROOT / name) for name in ['baseline', 'candidate']}
    assert result == {'baseline': BASE, 'candidate': CAND}, result
    return result

def resolved_compiler(tree):
    code = """import {createRequire} from 'node:module';import {realpathSync} from 'node:fs';import {join} from 'node:path';import {pathToFileURL} from 'node:url';
const req=createRequire(join(process.cwd(),'packages/cli/package.json'));
const {hostTscTsExecutable,checkerBackend}=await import(pathToFileURL(join(process.cwd(),'packages/compiler/dist/frontend/ts7/checker-backend.js')));
console.log(JSON.stringify({compiler:realpathSync(req.resolve('@scriptc/compiler')),checker:realpathSync(hostTscTsExecutable()),backend:checkerBackend()}));"""
    result = json.loads(output(['node', '--input-type=module', '-e', code], tree))
    assert result['compiler'] == str(tree / 'packages/compiler/dist/index.js') and result['backend'] == 'tsc-ts'
    executable = Path(result['checker']); assert executable.is_relative_to(tree / 'node_modules')
    result['checkerSha256'] = sha(executable.read_bytes())
    result['checkerPackageVersion'] = json.loads((executable.parent.parent / 'package.json').read_text())['version']
    assert result['checkerPackageVersion'] == ('0.1.3' if tree.name == 'baseline' else '0.2.0')
    result['checkerVersionOutput'] = output([executable, '--version'], tree)
    return result

def native_inputs(tree):
    paths = subprocess.check_output(['git', 'ls-files', '-z'], cwd=tree).decode().split('\0')
    return {p: sha((tree / p).read_bytes()) for p in paths if p and any(fnmatch.fnmatchcase(p, pattern) for pattern in NATIVE)}

def prepare():
    OUT.mkdir(parents=True, exist_ok=True)
    save(OUT / 'workflow-and-source.json', {'heads': heads(), 'workflowRef': os.environ['GITHUB_WORKFLOW_REF'], 'workflowSha': os.environ['GITHUB_WORKFLOW_SHA'], 'eventSha': os.environ['GITHUB_SHA'], 'node': output(['node', '--version']), 'pnpm': output(['pnpm', '--version'])})
    assert output(['node', '--version']) == 'v24.22.1'
    assert output(['pnpm', '--version']) == '11.1.3'
    for name in ['baseline', 'candidate']:
        assert execute(['pnpm', 'install', '--frozen-lockfile', '--package-import-method=copy'], OUT / f'{name}-install.log', ROOT / name) == 0
        assert execute(['pnpm', 'build'], OUT / f'{name}-build.log', ROOT / name) == 0
    artifact = json.loads(gh(f'actions/artifacts/{ARTIFACT}'))
    producer = json.loads(gh(f'actions/runs/{RUN}'))
    job = json.loads(gh(f'actions/jobs/{JOB}'))
    assert artifact['id'] == ARTIFACT and artifact['name'] == 'ci-native-linux-x64-gnu' and not artifact['expired']
    assert artifact['workflow_run']['id'] == RUN and artifact['digest'] == 'sha256:' + ZIP_SHA
    assert producer['head_sha'] == CAND and job['run_id'] == RUN and job['conclusion'] == 'success'
    raw = gh(f'actions/jobs/{JOB}/logs')
    (OUT / 'native-producer.log').write_bytes(raw)
    lines = re.sub(r'\x1b\[[0-9;]*[A-Za-z]', '', raw.decode()).splitlines()
    assert any('git log -1 --format=%H' in line and lines[i + 1].split()[-1] == CAND for i, line in enumerate(lines[:-1]))
    blob = gh(f'actions/artifacts/{ARTIFACT}/zip')
    assert sha(blob) == ZIP_SHA, 'Native artifact ZIP digest mismatch'
    archive_path = Path(os.environ['RUNNER_TEMP']) / 'native-pack' / 'native-linux-x64-gnu.tar.gz'
    archive_path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(io.BytesIO(blob)) as z:
        assert z.namelist() == ['native-linux-x64-gnu.tar.gz']
        archive_path.write_bytes(z.read('native-linux-x64-gnu.tar.gz'))
    inputs = {name: native_inputs(ROOT / name) for name in ['baseline', 'candidate']}
    assert inputs['baseline'] == inputs['candidate'] and len(inputs['baseline']) > 1000
    versions = {}
    for name in ['baseline', 'candidate']:
        tree = ROOT / name
        with tarfile.open(archive_path) as archive:
            for member in archive.getmembers():
                path = PurePosixPath(member.name)
                assert not path.is_absolute() and '..' not in path.parts
                assert any(member.name == p or member.name.startswith(p + '/') for p in ['packages/llvm-linux-x64-gnu/bin', 'packages/runtime-linux-x64-gnu/artifacts']) or member.name == 'packages/runtime-linux-x64-gnu/runtime-pack.json'
                assert member.isfile() or member.isdir(), 'Native archive must contain regular files/directories'
            archive.extractall(tree, filter='data')
        assert execute(['node', 'packages/runtime-linux-x64-gnu/scripts/verify.mjs'], OUT / f'{name}-runtime-verify.log', tree) == 0
        versions[name] = json.loads(output([tree / 'packages/llvm-linux-x64-gnu/bin/scriptc-llvm-codegen', 'version', '--format=json']))
        assert versions[name]['scriptc_package_version'] == '0.5.2' and versions[name]['llvm_version'] == '22.1.8' and str(versions[name]['protocol_version']) == '1'
        manifest = json.loads((tree / 'packages/runtime-linux-x64-gnu/runtime-pack.json').read_text())
        assert manifest['runtime_abi']['version'] == 54 and len(manifest['flavors']) == 7
        assert (tree / 'packages/cli/node_modules/@scriptc/compiler').resolve() == tree / 'packages/compiler'
        checker = tree / 'packages/compiler/node_modules/tsc-ts/package.json'
        assert json.loads(checker.read_text())['version'] == ('0.1.3' if name == 'baseline' else '0.2.0')
    save(OUT / 'native-proof.json', {'artifact': artifact, 'producerRun': RUN, 'producerJob': JOB, 'zipSha256': ZIP_SHA, 'tarSha256': sha(archive_path.read_bytes()), 'nativeSourceInputs': inputs, 'helperVersions': versions, 'resolvedCompilers': {name: resolved_compiler(ROOT / name) for name in ['baseline', 'candidate']}})

def seal():
    trees = {}
    for name in ['baseline', 'candidate']:
        tree = ROOT / name
        files, links = {}, {}
        def add(path):
            key = str(path.relative_to(tree))
            if path.is_symlink(): links[key] = os.readlink(path)
            elif path.is_file(): files[key] = sha(path.read_bytes())
        tracked = {p for p in subprocess.check_output(['git', 'ls-files', '-z'], cwd=tree).decode().split('\0') if p}
        for rel in tracked:
            if rel: add(tree / rel)
        def walk(folder):
            if not folder.is_dir(): return
            for current, dirs, names in os.walk(folder, followlinks=False):
                cur = Path(current)
                for entry in list(dirs):
                    if entry in {'.cache', '.scriptc'}: dirs.remove(entry)
                    elif (cur / entry).is_symlink(): add(cur / entry)
                for entry in names: add(cur / entry)
        walk(tree / 'node_modules')
        for package in (tree / 'packages').iterdir():
            for sub in ['dist', 'bin', 'artifacts', 'node_modules']: walk(package / sub)
            if (package / 'runtime-pack.json').is_file(): add(package / 'runtime-pack.json')
        status = output(['git', 'status', '--porcelain'], tree)
        assert not status, status
        stable = {p: h for p, h in files.items() if p in tracked or '/dist/' in p or p.startswith(('packages/llvm-linux-x64-gnu/bin/', 'packages/runtime-linux-x64-gnu/artifacts/')) or p == 'packages/runtime-linux-x64-gnu/runtime-pack.json'}
        trees[name] = {'head': output(['git', 'rev-parse', 'HEAD'], tree), 'files': files, 'symlinks': links, 'resolvedCompiler': resolved_compiler(tree), 'stableSourceDistNativeSha256': sha(json.dumps(stable, sort_keys=True).encode())}
    tools = {}
    for name, args in [('node', ['--version']), ('clang', ['--version']), ('zig', ['version']), ('llvm-config', ['--version'])]:
        path = Path(shutil.which(name)).resolve()
        tools[name] = {'path': str(path), 'sha256': sha(path.read_bytes()), 'version': output([path, *args])}
    return {'trees': trees, 'tools': tools, 'runnerImage': os.environ.get('ImageVersion')}

def run():
    phase, shard = os.environ['VALIDATION_PHASE'], int(os.environ['VALIDATION_SHARD'])
    assert phase in ['corpus', 'timing'] and (1 <= shard <= 16 if phase == 'corpus' else shard == 0)
    heads()
    common = ['node', '--max-old-space-size=8192', ROOT / 'baseline/scripts/zero-cost-gate.mjs', '--baseline=' + str(ROOT / 'baseline'), '--candidate=' + str(ROOT / 'candidate'), '--strict']
    selected = ['--set=corpus', '--corpus=all'] if phase == 'corpus' else ['--set=bench,self']
    listing = subprocess.check_output([str(x) for x in [*common, *selected, '--list']], cwd=ROOT / 'baseline', env=ENV)
    assert sha(listing) == SELECTION_SHA[phase]
    (OUT / 'all-selection.txt').write_bytes(listing)
    args = [*common, *selected, '--jobs=2', '--self-timing-runs=0', '--fixture-timing-runs=' + ('0' if phase == 'corpus' else '1'), '--timing-runs=' + ('0' if phase == 'corpus' else '5'), '--json=' + str(OUT / 'report.json')]
    if phase == 'corpus': args += [f'--shard={shard}/16']
    before = seal(); save(OUT / 'before.json', before)
    save(OUT / 'command.json', {'args': [str(x) for x in args], 'environment': {k: ENV[k] for k in ['CI', 'SCRIPTC_NO_CACHE', 'NO_COLOR']}, 'phase': phase, 'shard': shard})
    start = time.monotonic()
    code = execute(args, OUT / 'gate.log', ROOT / 'baseline')
    after = seal(); save(OUT / 'after.json', after)
    complete_timing = True
    if phase == 'timing' and (OUT / 'report.json').exists():
        rows = json.loads((OUT / 'report.json').read_text())['timing']['rows']
        complete_timing = len(rows) == 72 and sum(len(row['ratios']) for row in rows) == 350 and all(len(row['ratios']) == (5 if row['id'].startswith('bench/') else 1 if row['id'] == 'self/cli' else 2) for row in rows)
    save(OUT / 'receipt.json', {'exitCode': code, 'elapsedSeconds': time.monotonic() - start, 'sealsUnchanged': before == after, 'completeTimingCounts': complete_timing})
    assert before == after, 'Source, dependency, native artifact or tool inputs changed'
    assert code == 0, 'Stock gate failed; inspect unchanged report/log'
    assert complete_timing, 'Planned comparison timing pairs are missing'

def merge():
    target = ROOT / 'validation-merged'; target.mkdir(exist_ok=True)
    source_run = json.loads(gh(f'actions/runs/{MEASUREMENT_RUN}'))
    source_jobs = json.loads(gh(f'actions/runs/{MEASUREMENT_RUN}/jobs?per_page=100'))
    save(target / 'original-run-proof.json', {'run': source_run, 'jobs': source_jobs, 'measurementWorkflowSha': MEASUREMENT_WORKFLOW_SHA, 'mergerWorkflowSha': os.environ['GITHUB_WORKFLOW_SHA'], 'mergerWorkflowRef': os.environ['GITHUB_WORKFLOW_REF'], 'mergeSourceHeads': heads(), 'node': output(['node', '--version'])})
    assert_measurement_metadata(source_run, source_jobs)
    assert output(['node', '--version']) == 'v24.22.1'
    reports = [ROOT / 'reports' / f'tsc-ts-02-corpus-{i}' / 'report.json' for i in range(1, 17)] + [ROOT / 'reports/tsc-ts-02-timing-0/report.json']
    missing = [str(p.relative_to(ROOT)) for p in reports if not p.is_file()]
    save(target / 'completeness.json', {'missingReports': missing})
    assert not missing, 'A shard/timing report is missing'
    rows = [json.loads(p.read_text()) for p in reports]
    ids = [row['id'] for report in rows for row in report['programs']]
    assert len(ids) == len(set(ids)) == 8705
    selected = set()
    for index, phase in [(0, 'corpus'), (-1, 'timing')]:
        listing = reports[index].with_name('all-selection.txt').read_bytes()
        assert sha(listing) == SELECTION_SHA[phase]
        selected.update(listing.decode().splitlines())
    assert set(ids) == selected, 'Actual report IDs do not cover the frozen selections'
    for report in rows:
        assert_report_revision(report['trees']['baseline']['revision'], BASE)
        assert_report_revision(report['trees']['candidate']['revision'], CAND)
        assert report['schema'] == 1 and report['strict'] is True and report['allow'] is None and report['allowPrograms'] is None and report['baselineCache'] is None
        assert Path(report['trees']['baseline']['root']) == ROOT / 'baseline' and Path(report['trees']['candidate']['root']) == ROOT / 'candidate'
    receipts = [json.loads(p.with_name('receipt.json').read_text()) for p in reports]
    accepted = all(row['exitCode'] == 0 and row['sealsUnchanged'] and row['completeTimingCounts'] for row in receipts)
    assert accepted, 'A shard seal or planned timing-count validation failed'
    invariant = None
    for report in reports:
        folder = report.parent
        before = json.loads((folder / 'before.json').read_text()); after = json.loads((folder / 'after.json').read_text())
        assert before == after, 'A raw before/after seal differs'
        assert {name: before['trees'][name]['head'] for name in ['baseline', 'candidate']} == {'baseline': BASE, 'candidate': CAND}
        workflow = json.loads((folder / 'workflow-and-source.json').read_text()); native = json.loads((folder / 'native-proof.json').read_text())
        assert workflow['heads'] == {'baseline': BASE, 'candidate': CAND} and workflow['workflowSha'] == MEASUREMENT_WORKFLOW_SHA
        assert native['zipSha256'] == ZIP_SHA and native['producerRun'] == RUN and native['producerJob'] == JOB
        current = {'workflowSha': workflow['workflowSha'], 'tools': before['tools'], 'zipSha256': native['zipSha256'], 'nativeInputs': native['nativeSourceInputs'], 'excludedInstallMetadataPaths': sorted(INSTALL_METADATA), 'trees': {name: cross_job_tree(before['trees'][name]) for name in ['baseline', 'candidate']}}
        if invariant is None: invariant = current
        assert invariant == current, 'Source, native, resolved checker, workflow or tool invariants differ across jobs'
    timing = rows[-1]['timing']['rows']
    assert len(timing) == 72 and sum(len(row['ratios']) for row in timing) == 350
    assert all(len(row['ratios']) == (5 if row['id'].startswith('bench/') else 1 if row['id'] == 'self/cli' else 2) for row in timing)
    save(target / 'cross-job-invariants.json', invariant)
    code = execute(['node', ROOT / 'baseline/scripts/zero-cost-merge.mjs', '--json=' + str(target / 'merged.json'), *reports], target / 'merge.log')
    save(target / 'completeness.json', {'programs': len(ids), 'reports': len(reports), 'officialMergeExit': code, 'allRunnerReceiptsPassed': accepted, 'reportSha256': {str(p.relative_to(ROOT)): sha(p.read_bytes()) for p in reports}})
    assert code == 0, 'Official stock merger failed'
    assert accepted, 'A shard seal or planned timing-count validation failed'

assert os.environ['GITHUB_REPOSITORY'].lower() == FORK.lower()
assert sys.argv[1] == 'merge', 'Recovery only merges preserved reports; measurement entry points are disabled'
merge()
