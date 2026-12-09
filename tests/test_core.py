# SPDX-License-Identifier: AGPL-3.0-or-later
import concurrent.futures
from contextlib import ExitStack, redirect_stdout
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'app'))
import runtime
runtime.prepare_environment()
from translate_pdf import selected_source_pages, compose_compare, remove_margin_numbers, sha256, report_rate_limit_notices
from model_catalog import normalize_models, save_translation_selection
from batch_translate import BatchManager, CodexRateLimitError, cache_key, validate_results
import fitz


class CoreTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory(dir=runtime.ROOT/'tmp')
        self.root=Path(self.temp.name)
    def tearDown(self):self.temp.cleanup()

    def test_page_ranges_and_pairing(self):
        self.assertEqual(selected_source_pages('4,1,3-4',4),[0,2,3])
        self.assertEqual(selected_source_pages('-2,4-',4),[0,1,3])
        for spec in ['0','5','3-1','-','a']:
            with self.assertRaises(ValueError):selected_source_pages(spec,4)
        source=self.root/'original.pdf';zh=self.root/'translated.pdf';out=self.root/'compare.pdf'
        with fitz.open() as doc:
            for i in range(4):
                p=doc.new_page(width=300,height=400);p.insert_text((25,45),f'ORIGINAL {i+1}')
            doc.save(source)
        with fitz.open() as doc:
            for i in [0,2,3]:
                p=doc.new_page(width=300,height=400);p.insert_text((25,45),f'中文第{i+1}页',fontname='china-s')
            doc.save(zh)
        before=sha256(source)
        compose_compare(zh,source,[0,2,3],out)
        with fitz.open(out) as doc,fitz.open(source) as original:
            self.assertEqual(len(doc),3)
            for i,k in enumerate([0,2,3]):
                page=doc[i]
                self.assertEqual(page.rect.width,600)
                self.assertIn(f'中文第{k+1}页',page.get_text(clip=fitz.Rect(0,0,300,400)).replace(' ',''))
                self.assertIn(f'ORIGINAL {k+1}',page.get_text(clip=fitz.Rect(300,0,600,400)))
                self.assertEqual(page.get_pixmap(clip=fitz.Rect(300,0,600,400)).samples,original[k].get_pixmap().samples)
        self.assertEqual(sha256(source),before)
        with self.assertRaises(RuntimeError):compose_compare(zh,source,[0],self.root/'bad.pdf')

    def test_line_numbers_only_removed_on_copy(self):
        source=self.root/'lines.pdf';clean=self.root/'clean.pdf'
        with fitz.open() as doc:
            p=doc.new_page(width=500,height=500)
            for i in range(12):
                p.insert_text((5,70+i*20),str(i+1),fontsize=9)
                p.insert_text((70,70+i*20),'Cognitive diagnosis retains citation [12] and value 0.83.',fontsize=10)
            doc.save(source)
        before=sha256(source)
        self.assertEqual(remove_margin_numbers(source,clean),12)
        self.assertEqual(sha256(source),before)
        with fitz.open(clean) as doc:
            self.assertIn('[12]',doc[0].get_text());self.assertIn('0.83',doc[0].get_text())

    def test_auth_rejects_api_mode(self):
        (self.root/'auth.json').write_text(json.dumps({'auth_mode':'apikey','OPENAI_API_KEY':'unit-fixture-not-a-real-key'}))
        with patch.object(runtime,'CODEX_HOME',self.root):
            with self.assertRaises(RuntimeError):runtime.ensure_chatgpt_auth()

    def test_official_models_and_effort_validation(self):
        rows=[{'model':'unit-model','supportedReasoningEfforts':[{'reasoningEffort':'unit-low'},{'reasoningEffort':'unit-high'}],'defaultReasoningEffort':'unit-low','isDefault':True}]
        models=normalize_models(rows)
        self.assertEqual(models[0]['efforts'],['unit-low','unit-high'])
        from model_catalog import CODEX_HOME
        (self.root/'config.toml').write_text('model_provider="openai"\n')
        with patch('model_catalog.CODEX_HOME',self.root),patch('runtime.CODEX_HOME',self.root),patch('model_catalog.write_pdf_config'):
            saved=save_translation_selection('unit-model','unit-low',models)
            self.assertEqual(saved['model'],'unit-model')
            self.assertEqual(saved['model_reasoning_effort'],'unit-low')
            with self.assertRaises(ValueError):save_translation_selection('other','unit-low',models)
            with self.assertRaises(ValueError):save_translation_selection('unit-model','unsupported',models)

    def test_placeholders_and_profile_separation(self):
        good={'p0':'中文 {v1} <style id="2">公式</style> [12] 0.83'}
        src={'p0':'English {v1} <style id="2">formula</style> [12] 0.83'}
        self.assertEqual(validate_results(src,good),good)
        for bad in [{'p0':'中文'}, {}, {'p0':''}]:
            with self.assertRaises(RuntimeError):validate_results(src,bad)
        self.assertNotEqual(cache_key('same',{'model':'m','effort':'low'}),cache_key('same',{'model':'m','effort':'high'}))

    def test_batch_producers_supply_eight_full_batches(self):
        from translation_settings import BATCH_SIZE, CONCURRENCY, PARAGRAPH_WORKERS
        profile={'model':'unit-model','model_reasoning_effort':'low','model_provider':'openai'}
        all_running=threading.Event()
        release=threading.Event()
        lock=threading.Lock()
        active=peak=0
        def runner(sources,identifier):
            nonlocal active,peak
            with lock:
                active+=1
                peak=max(peak,active)
                if active==CONCURRENCY:all_running.set()
            if not release.wait(10):raise RuntimeError('producer queue stalled')
            with lock:active-=1
            return {key:'译文 '+value for key,value in sources.items()},{}
        texts=[f'unique paragraph {i} {{v1}}' for i in range(BATCH_SIZE*CONCURRENCY)]
        with patch('batch_translate.translation_codex',return_value=['unit-codex']),patch('batch_translate.translation_profile',return_value=(profile,'unit')):
            manager=BatchManager(job_dir=self.root/'parallel',runner=runner,cache_path=self.root/'parallel.db')
            try:
                with concurrent.futures.ThreadPoolExecutor(max_workers=PARAGRAPH_WORKERS) as producers:
                    futures=[producers.submit(manager.translate,text) for text in texts]
                    try:
                        self.assertTrue(all_running.wait(10),'paragraph producers could not fill all batch consumers')
                        self.assertEqual(peak,CONCURRENCY)
                        self.assertEqual(manager.stats['active_batches'],CONCURRENCY)
                    finally:release.set()
                    results=[future.result(timeout=10) for future in futures]
                self.assertEqual(results,['译文 '+text for text in texts])
                self.assertEqual(manager.stats['translated'],len(texts))
                self.assertEqual(manager.stats['failed_batches'],0)
                self.assertEqual(manager.translate(texts[0]),results[0])
                self.assertEqual(manager.stats['cache_hits'],1)
            finally:
                release.set()
                manager.pool.shutdown(wait=True)

    def test_rate_limit_combines_cooldowns_for_the_same_round(self):
        profile = {'model': 'test', 'model_reasoning_effort': 'low', 'model_provider': 'openai'}
        with (
            patch('batch_translate.translation_codex', return_value=['test']),
            patch('batch_translate.translation_profile', return_value=(profile, 'test')),
            patch('batch_translate.time.monotonic', side_effect=[100, 102, 103, 151, 161]),
            redirect_stdout(io.StringIO()) as translation_log,
        ):
            manager = BatchManager(self.root / 'job', cache_path=self.root / 'cache.db')
            self.addCleanup(manager.pool.shutdown)
            manager.limit_requests('a', 44)
            manager.limit_requests('b', 42)
            self.assertEqual(manager.stats['batch_limit'], 4)
            self.assertEqual(len(manager.stats['rate_limit_notices']), 1)
            manager.limit_requests('c', 48)
            self.assertEqual(manager.resume_at, 151)
            manager.limit_requests('d', None)
            self.assertEqual(manager.resume_at, 161)
            self.assertEqual(manager.stats['batch_limit'], 2)
            manager.limit_requests('e', None)
            self.assertEqual(manager.stats['batch_limit'], 1)
        with redirect_stdout(io.StringIO()) as gui_log:
            seen = report_rate_limit_notices(manager.stats, 0)
            self.assertEqual(report_rate_limit_notices(manager.stats, seen), seen)
        self.assertIn('并行上限由 8 批降至 4 批', translation_log.getvalue())
        self.assertEqual(gui_log.getvalue().count('并行上限由 8 批降至 4 批'), 1)
        self.assertIn('预计 48 秒后', gui_log.getvalue())

    def test_rate_limit_pauses_queued_requests_and_limits_new_slots(self):
        profile = {'model': 'test', 'model_reasoning_effort': 'low', 'model_provider': 'openai'}
        entered = {key: threading.Event() for key in 'abc'}
        releases = {key: threading.Event() for key in 'ab'}

        def runner(sources, identifier):
            entered[identifier].set()
            if identifier in releases and not releases[identifier].wait(5):
                raise RuntimeError('test did not release the request')
            return sources, {}

        with (
            patch('batch_translate.CONCURRENCY', 2),
            patch('batch_translate.translation_codex', return_value=['test']),
            patch('batch_translate.translation_profile', return_value=(profile, 'test')),
            redirect_stdout(io.StringIO()),
            concurrent.futures.ThreadPoolExecutor(max_workers=3) as callers,
        ):
            manager = BatchManager(self.root / 'job', runner=runner, cache_path=self.root / 'cache.db')
            self.addCleanup(manager.pool.shutdown)
            try:
                a = callers.submit(manager.request, {'p0': 'a'}, 'a')
                self.assertTrue(entered['a'].wait(3))
                manager.limit_requests('a', 60)
                b = callers.submit(manager.request, {'p0': 'b'}, 'b')
                releases['a'].set()
                a.result(timeout=3)
                self.assertFalse(entered['b'].wait(0.1))
                with manager.ready:
                    manager.resume_at = 0
                    manager.ready.notify_all()
                self.assertTrue(entered['b'].wait(3))
                c = callers.submit(manager.request, {'p0': 'c'}, 'c')
                self.assertFalse(entered['c'].wait(0.1))
                releases['b'].set()
                b.result(timeout=3)
                c.result(timeout=3)
                self.assertEqual(manager.stats['active_batches'], 0)
            finally:
                for release in releases.values():
                    release.set()
                with manager.ready:
                    manager.resume_at = 0
                    manager.ready.notify_all()

    def test_rate_limit_from_cli_stderr_replays_only_failed_call_once(self):
        profile = {'model': 'test', 'model_reasoning_effort': 'low', 'model_provider': 'openai'}
        cli = self.root / 'fake_cli.py'
        cli.write_text("""import json
from pathlib import Path
import sys
import time

out = Path(sys.argv[sys.argv.index('-o') + 1])
sources = json.load(sys.stdin)
name = out.parent.name
if 'quota' in name:
    print('HTTP 429 insufficient_quota', file=sys.stderr, flush=True)
    sys.exit(1)
print('retrying sampling request (1/5 in 30ms)... last status: 429 Too Many Requests',
      file=sys.stderr, flush=True)
if name == 'batch-cli-recovers':
    release = out.parent / 'allow-completion'
    end = time.monotonic() + 5
    while not release.exists() and time.monotonic() < end:
        time.sleep(0.01)
    if not release.exists():
        sys.exit(2)
if 'persistent' in name or ('replay' in name and not name.endswith('-rate-limit-retry')):
    print(json.dumps({'type': 'turn.failed', 'error': {'message': 'HTTP 429 Too Many Requests'}}))
    sys.exit(1)
out.write_text(json.dumps(sources), encoding='utf-8')
print(json.dumps({'type': 'turn.completed'}))
""", encoding='utf-8')
        (self.root / 'tmp').mkdir()
        sources = {'p0': 'Translation sample {v1}'}
        with (
            patch('batch_translate.ROOT', self.root),
            patch('batch_translate.translation_codex', return_value=[sys.executable, '-B', str(cli)]),
            patch('batch_translate.translation_profile', return_value=(profile, 'test')),
            (self.root / 'translation.log').open('w', encoding='utf-8') as translation_log,
            redirect_stdout(translation_log),
        ):
            manager = BatchManager(self.root / 'job', cache_path=self.root / 'cache.db')
            self.addCleanup(manager.pool.shutdown)
            observe = manager.limit_requests

            def allow_completion(identifier, delay):
                observe(identifier, delay)
                (self.root / 'tmp' / ('batch-' + identifier) / 'allow-completion').touch()

            with patch.object(manager, 'limit_requests', side_effect=allow_completion):
                self.assertEqual(manager.request(sources, 'cli-recovers')[0], sources)
            self.assertFalse((self.root / 'tmp/batch-cli-recovers-rate-limit-retry').exists())
            self.assertEqual(manager.request(sources, 'replay')[0], sources)
            self.assertTrue((self.root / 'tmp/batch-replay-rate-limit-retry/result.json').is_file())
            self.assertIn('429 Too Many Requests', (self.root / 'tmp/batch-replay/stderr.log').read_text(encoding='utf-8'))
            with self.assertRaises(CodexRateLimitError):
                manager.request(sources, 'persistent')
            self.assertEqual(len(list((self.root / 'tmp').glob('batch-persistent*'))), 2)
            rounds = manager.rate_limit_rounds
            with self.assertRaisesRegex(RuntimeError, 'Codex 调用失败'):
                manager.request(sources, 'quota')
            self.assertEqual(manager.rate_limit_rounds, rounds)
            self.assertFalse((self.root / 'tmp/batch-quota-rate-limit-retry').exists())
        log = (self.root / 'translation.log').read_text(encoding='utf-8')
        self.assertIn('Codex 请求触发限流（HTTP 429）', log)
        self.assertEqual(log.count('已排队自动补跑一次'), 2)

    def test_timeout_replay_processes_choose_valid_winner_and_release_slots(self):
        profile = {'model': 'test', 'model_reasoning_effort': 'low', 'model_provider': 'openai'}
        cli = self.root / 'fake_timeout_cli.py'
        cli.write_text("""import json
from pathlib import Path
import sys
import time

out = Path(sys.argv[sys.argv.index('-o') + 1])
sources = json.load(sys.stdin)
name = out.parent.name
replay = name.endswith('-timeout-replay')
job = name.removesuffix('-timeout-replay')
flag = out.parent.parent / (job + '-replay-running')
if replay:
    flag.touch()
if 'cooldown' in job:
    print('retrying sampling request (1/5 in 4s)... last status: 429 Too Many Requests',
          file=sys.stderr, flush=True)
    time.sleep(3)
elif 'first-wins' in job and not replay:
    until = time.monotonic() + 12
    while not flag.exists() and time.monotonic() < until:
        time.sleep(0.02)
    if not flag.exists():
        sys.exit(3)
elif 'invalid-first' in job and not replay:
    until = time.monotonic() + 12
    while not flag.exists() and time.monotonic() < until:
        time.sleep(0.02)
    if not flag.exists():
        sys.exit(3)
    sources = {key: 'changed placeholder' for key in sources}
elif 'replay-errors' in job and replay:
    sys.exit(3)
elif 'both-hang' in job or 'replay-errors' in job or not replay or 'first-wins' in job:
    time.sleep(15)
if 'full' in job and not (out.parent.parent / job / 'timing.json').exists():
    sys.exit(3)
label = 'second ' if replay else 'first '
out.write_text(json.dumps({key: label + value for key, value in sources.items()}), encoding='utf-8')
print(json.dumps({'type': 'turn.completed'}))
""", encoding='utf-8')
        (self.root / 'tmp').mkdir()
        sources = {'p0': 'Example {v1}'}
        cases = [
            ('first-wins', 2, 'first Example {v1}'),
            ('invalid-first', 2, 'second Example {v1}'),
            ('full', 1, 'second Example {v1}'),
            ('both-hang', 2, None),
            ('replay-errors', 2, None),
            ('cooldown', 2, 'first Example {v1}'),
        ]
        for name, limit, expected in cases:
            with (
                self.subTest(name=name),
                patch('batch_translate.ROOT', self.root),
                patch('batch_translate.CONCURRENCY', limit),
                patch('batch_translate.FIRST_ATTEMPT_TIMEOUT', 30 if name == 'cooldown' else 2),
                patch('batch_translate.REPLAY_TIMEOUT', 4),
                patch('batch_translate.translation_codex', return_value=[sys.executable, '-I', '-B', str(cli)]),
                patch('batch_translate.translation_profile', return_value=(profile, 'test')),
                redirect_stdout(io.StringIO()) as translation_log,
            ):
                manager = BatchManager(self.root / ('job-' + name), cache_path=self.root / (name + '.db'))
                with ExitStack() as cleanup:
                    cleanup.callback(manager.pool.shutdown, wait=True)
                    if name == 'cooldown':
                        observe = manager.limit_requests

                        def reach_timeout(identifier, delay):
                            observe(identifier, delay)
                            cleanup.enter_context(patch('batch_translate.FIRST_ATTEMPT_TIMEOUT', 0))

                        cleanup.enter_context(patch.object(manager, 'limit_requests', side_effect=reach_timeout))
                    if expected is None:
                        with self.assertRaisesRegex(RuntimeError, '补跑后仍未完成'):
                            manager.request(sources, name)
                    else:
                        result, _ = manager.request(sources, name)
                        self.assertEqual(result['p0'], expected)
                    self.assertEqual(manager.stats['active_batches'], 0)
                    events = [json.loads(line) for line in
                              (manager.job_dir / 'codex-calls.jsonl').read_text(encoding='utf-8').splitlines()]
                    active = peak = 0
                    for event in events:
                        active += (event['event'] == 'codex_request_started') - (event['event'] == 'codex_request_finished')
                        peak = max(peak, active)
                        self.assertGreaterEqual(active, 0)
                    self.assertEqual(active, 0)
                    self.assertLessEqual(peak, limit)
                    replay_path = self.root / 'tmp' / ('batch-' + name + '-timeout-replay')
                    self.assertEqual(replay_path.is_dir(), name != 'cooldown')
                    self.assertEqual(translation_log.getvalue().count('补跑时限'), int(name != 'cooldown'))
                    if name == 'full':
                        self.assertIn('并行名额已满', translation_log.getvalue())
                    if name == 'first-wins':
                        self.assertIn('采用第 1 次调用', translation_log.getvalue())
                        self.assertFalse((replay_path / 'result.json').exists())
                    with redirect_stdout(io.StringIO()) as gui_log:
                        report_rate_limit_notices(manager.stats, 0)
                    self.assertNotIn('补跑时限', gui_log.getvalue())
                    self.assertNotIn('批次补跑后仍未完成', gui_log.getvalue())
                    self.assertNotIn('采用第', gui_log.getvalue())
                    if name == 'cooldown':
                        self.assertEqual(manager.rate_limit_rounds, 1)

    def test_validation_retries_only_invalid_paragraph_and_keeps_cache(self):
        profile={'model':'unit-model','model_reasoning_effort':'low','model_provider':'openai'}
        calls=[]
        def runner(sources, identifier):
            calls.append(dict(sources))
            result={key:'译文 '+value for key,value in sources.items()}
            if len(calls)==1:result['p1']='漏掉公式'
            return result, {}
        with patch('batch_translate.translation_codex',return_value=['unit-codex']),patch('batch_translate.translation_profile',return_value=(profile,'unit')):
            m=BatchManager(job_dir=self.root/'retry',runner=runner,cache_path=self.root/'retry.db')
            try:
                sources={'p0':'Good {v1}', 'p1':'Bad {v2} {v3}'}
                with redirect_stdout(io.StringIO()) as translation_log:
                    result,_=m.validated_batch(sources,'unit-batch')
                self.assertIn('译文校验失败，批次 unit-batch 的段落 p1 开始第 1/2 次重试。', translation_log.getvalue())
                with redirect_stdout(io.StringIO()) as gui_log:
                    report_rate_limit_notices(m.stats, 0)
                self.assertEqual(gui_log.getvalue(), '')
                self.assertEqual(result['p1'],'译文 Bad {v2} {v3}')
                self.assertEqual(calls,[sources,{'p1':sources['p1']}])
                self.assertEqual(m.stats['validation_retries'],1)
                self.assertEqual(m.translate(sources['p0']),result['p0'])
                self.assertEqual(m.translate(sources['p1']),result['p1'])
                self.assertEqual(len(calls),2)
            finally:m.pool.shutdown(wait=True)

    def test_persistent_validation_failure_keeps_valid_peers_and_blocks_delivery(self):
        profile={'model':'unit-model','model_reasoning_effort':'low','model_provider':'openai'}
        calls=[]
        def runner(sources, identifier):
            calls.append(dict(sources))
            return {key:('译文 '+value if key=='p0' else '损坏') for key,value in sources.items()},{}
        with patch('batch_translate.translation_codex',return_value=['unit-codex']),patch('batch_translate.translation_profile',return_value=(profile,'unit')):
            m=BatchManager(job_dir=self.root/'permanent',runner=runner,cache_path=self.root/'permanent.db')
            try:
                with self.assertRaisesRegex(RuntimeError,'重试两次'):
                    m.validated_batch({'p0':'Valid {v1}','p1':'Invalid {v2}'},'unit')
                self.assertEqual(len(calls),3)
                self.assertEqual(m.translate('Valid {v1}'),'译文 Valid {v1}')
                with m.connect() as db:
                    self.assertEqual(db.execute('SELECT count(*) FROM translations').fetchone()[0],1)
            finally:m.pool.shutdown(wait=True)

    def test_transport_error_is_not_retried_as_bad_translation(self):
        profile={'model':'unit-model','model_reasoning_effort':'low','model_provider':'openai'}
        with patch('batch_translate.translation_codex',return_value=['unit-codex']),patch('batch_translate.translation_profile',return_value=(profile,'unit')):
            from unittest.mock import Mock
            runner=Mock(side_effect=RuntimeError('login failed'))
            m=BatchManager(job_dir=self.root/'transport',runner=runner,cache_path=self.root/'transport.db')
            try:
                with self.assertRaisesRegex(RuntimeError,'login failed'):m.validated_batch({'p0':'Text'},'unit')
                self.assertEqual(runner.call_count,1)
            finally:m.pool.shutdown(wait=True)

    def test_batch_deduplication_cache_and_failure_guard(self):
        profile={'model':'unit-model','model_reasoning_effort':'low','model_provider':'openai'}
        calls=[]
        def runner(sources,identifier):
            calls.append(sources);return {key:'译文 '+value for key,value in sources.items()},{}
        with patch('batch_translate.translation_codex',return_value=['unit-codex']),patch('batch_translate.translation_profile',return_value=(profile,'unit')):
            manager=BatchManager(job_dir=self.root/'job',runner=runner,cache_path=self.root/'cache.db')
            with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
                results=list(pool.map(manager.translate,['sample {v1}']*8))
            self.assertEqual(len(set(results)),1);self.assertEqual(len(calls),1)
            self.assertEqual(manager.translate('sample {v1}'),results[0]);self.assertEqual(len(calls),1)
            self.assertEqual(manager.stats['failed_batches'],0)
            manager.pool.shutdown(wait=True)
            failed=BatchManager(job_dir=self.root/'failed',runner=lambda sources,i:({},{}),cache_path=self.root/'fail-cache.db')
            with self.assertRaises(RuntimeError):failed.translate('must translate {v1}')
            self.assertTrue((self.root/'failed/batch-failed.json').is_file())
            failed.pool.shutdown(wait=True)


if __name__=='__main__':unittest.main()
