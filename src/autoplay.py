"""Host transcript recovery: official visible UI first, optional automated playback.

The official watch page plays at 1x in a dedicated Chrome profile while
realtime_worker.py records system audio. Player state is read from the page every
quarter second and submitted as worker evidence, so ads and stalls can be cut
from the recording afterwards. A bot check or consent wall stops the session:
it is reported, never worked around.
"""
import array
from collections import deque
import hashlib
import logging
import math
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

from realtime_fallback import get_project_root, interrupted, load_config
from browser_transcript import VisibleTranscriptReader

logger = logging.getLogger('playback_bot')

# Multi-output device (Mac mini speakers + BlackHole) and the loopback it feeds.
CAPTURE_OUTPUT = 'Fanding Capture'
CAPTURE_INPUT = 'BlackHole 2ch'
OUTPUT_TOOL_SOURCE = Path.home() / 'PersonalAgent' / 'fanding-kb' / 'lib' / 'fkb_set_output.swift'
FKB_LIB = Path.home() / 'PersonalAgent' / 'fanding-kb' / 'lib'

# System output -> loopback input pairs, tried in order until a test tone is heard.
# When Jump owns the default output, verify its own loopback before these local routes.
ROUTES = ((CAPTURE_OUTPUT, CAPTURE_INPUT), ('BlackHole 2ch', 'BlackHole 2ch'))
LOOPBACK_MIN_DB = -45.0
TONE_SECONDS = 2

POLL_SECONDS = 0.25
SUBMIT_EVERY = 5
READY_TIMEOUT = 90
TRANSCRIBE_TIMEOUT = 3600

SNAPSHOT_JS = """() => {
  const v = document.querySelector('video');
  const p = document.querySelector('#movie_player');
  if (!v || !p) return null;
  const ad = p.classList.contains('ad-showing');
  return {video_id: new URL(location.href).searchParams.get('v'),
          current_time: v.currentTime, duration: v.duration, rate: v.playbackRate,
          paused: v.paused, ended: v.ended && !ad, muted: v.muted || v.volume === 0, ad,
          buffering: !v.ended && (v.readyState < 3 || !isFinite(v.duration)),
          captured_at: Date.now() / 1000};
}"""

# Distinguish an explicit bot/consent wall from a generic player error.
WALL_JS = """() => {
  const text = document.body ? document.body.innerText.slice(0, 5000) : '';
  if (location.hostname.startsWith('consent.') || document.querySelector('iframe[src*="recaptcha"]')
      || /not a bot|unusual traffic|로봇이 아닙니다|봇이 아님|비정상적인 트래픽/i.test(text)) return 'bot_check';
  const error = document.querySelector('.ytp-error');
  return error && error.offsetParent !== null ? 'player_error' : null;
}"""

WALL_MESSAGES = {
    'bot_check': 'YouTube가 봇 확인이나 동의 화면을 띄웠습니다',
    'player_error': 'YouTube 플레이어가 오류 화면으로 멈췄습니다. 원인은 추가 확인이 필요합니다',
}


def refused(reason):
    return PlaybackStopped(f'{WALL_MESSAGES[reason]}. 우회하지 않습니다')

AUTOPLAY_OFF_JS = """() => {
  const toggle = document.querySelector('.ytp-autonav-toggle-button');
  if (toggle && toggle.getAttribute('aria-checked') === 'true') (toggle.closest('button') || toggle).click();
  return toggle ? toggle.getAttribute('aria-checked') : null;
}"""

SKIP_AD_JS = """() => {
  const button = document.querySelector('.ytp-skip-ad-button, .ytp-ad-skip-button-modern, .ytp-ad-skip-button');
  if (button && button.offsetParent !== null) { button.click(); return true; }
  return false;
}"""

SKIP_AD_SELECTOR = '.ytp-skip-ad-button, .ytp-ad-skip-button-modern, .ytp-ad-skip-button'

RESUME_AD_JS = """() => {
  const v = document.querySelector('video');
  const p = document.querySelector('#movie_player');
  if (v && p && p.classList.contains('ad-showing') && v.paused) { v.play(); return true; }
  return false;
}"""

READY_AT_ZERO_JS = """() => {
  const v = document.querySelector('video');
  v.pause(); v.currentTime = 0; v.playbackRate = 1; v.muted = false;
  if (v.volume === 0) v.volume = 1;
}"""


class PlaybackStopped(Exception):
    """The whole session must stop (bot check, consent wall, browser gone, no recorder)."""


def default_output():
    """Current macOS default output device name, read the same way fkb-rec reads it."""
    text = subprocess.run(['system_profiler', 'SPAudioDataType'], capture_output=True,
                          text=True, timeout=60).stdout
    name = None
    for line in text.splitlines():
        if re.match(r'^\s+\S.*:$', line):
            name = line.strip()[:-1]
        elif 'Default Output Device: Yes' in line:
            return name
    return None


def set_output(name):
    """Select a default output with fanding-kb's CoreAudio tool, built on first use."""
    tool = get_project_root() / 'data' / '.fkb-set-output'
    if not tool.exists() or OUTPUT_TOOL_SOURCE.stat().st_mtime > tool.stat().st_mtime:
        subprocess.run(['swiftc', str(OUTPUT_TOOL_SOURCE), '-o', str(tool)],
                       check=True, capture_output=True, timeout=300)
    result = subprocess.run([str(tool), name], capture_output=True, text=True, timeout=30)
    if result.returncode != 0:
        raise PlaybackStopped(f'소리 출력을 {name}(으)로 바꾸지 못했습니다: {result.stderr.strip()}')


class CaptureBusy(PlaybackStopped):
    """Another recording holds the shared capture lock; retry later."""


def input_index(name):
    """AVFoundation index of an audio input with exactly this name, as fkb-rec matches it."""
    listing = subprocess.run(['ffmpeg', '-hide_banner', '-f', 'avfoundation', '-list_devices', 'true',
                              '-i', ''], capture_output=True, text=True, timeout=60).stderr
    audio = False
    for line in listing.splitlines():
        if 'AVFoundation audio devices' in line:
            audio = True
            continue
        match = re.search(r'\[(\d+)\] (.+?)\s*$', line) if audio else None
        if match and match.group(2) == name:
            return match.group(1)
    return None


def mean_volume(path):
    text = subprocess.run(['ffmpeg', '-hide_banner', '-i', str(path), '-af', 'volumedetect',
                           '-f', 'null', '-'], capture_output=True, text=True, timeout=60).stderr
    match = re.search(r'mean_volume: (-?[\d.]+) dB', text)
    return float(match.group(1)) if match else None


def loopback_level(output, input_name):
    """Switch to output, play a short tone and return the level recorded from input_name."""
    index = input_index(input_name)
    if index is None:
        return None
    set_output(output)
    time.sleep(1)
    def check_selected():
        current = default_output()
        if current != output:
            raise PlaybackStopped(f'출력 선택 {output}, 실제 기본 출력 {current or "확인 불가"}')

    check_selected()
    tone = get_project_root() / 'data' / '.loopback-tone.wav'
    if not tone.exists():
        subprocess.run(['ffmpeg', '-loglevel', 'error', '-y', '-f', 'lavfi', '-i',
                        f'sine=f=440:d={TONE_SECONDS}', '-af', 'volume=0.15', str(tone)],
                       check=True, timeout=60)
    with tempfile.TemporaryDirectory(prefix='loopback-') as temp:
        capture = Path(temp) / 'capture.wav'
        recorder = subprocess.Popen(['ffmpeg', '-loglevel', 'error', '-y', '-f', 'avfoundation',
                                     '-i', f':{index}', '-t', str(TONE_SECONDS + 0.5),
                                     '-ac', '1', '-ar', '16000', str(capture)])
        try:
            time.sleep(0.3)
            subprocess.run(['afplay', str(tone)], timeout=30)
            recorder.wait(timeout=30)
            check_selected()
        finally:
            if recorder.poll() is None:
                recorder.kill()
                recorder.wait()
        return mean_volume(capture) if capture.exists() else None


def jump_recorder():
    source = Path(__file__).with_name('jump_audio.c')
    digest = hashlib.sha256(source.read_bytes()).hexdigest()[:16]
    cache = Path.home() / 'Library/Caches/Youtube_summary'
    cache.mkdir(parents=True, exist_ok=True)
    binary = cache / f'jump-audio-{digest}'
    if not binary.exists():
        with tempfile.TemporaryDirectory(dir=cache) as build:
            compiled = Path(build) / 'jump-audio'
            subprocess.run(['/usr/bin/clang', '-O2', '-framework', 'AudioToolbox', '-framework',
                            'CoreAudio', '-framework', 'CoreFoundation', str(source), '-o', str(compiled)],
                           check=True, timeout=90)
            compiled.replace(binary)
    return binary


def jump_loopback_level():
    """Measure tone continuity on the actual recorder's native mono PCM feed."""
    if default_output() != 'Jump Desktop Audio':
        return None
    with tempfile.TemporaryDirectory(prefix='youtube-jump-probe-') as temp:
        tone = Path(temp) / 'tone.wav'
        audio = Path(temp) / 'capture.pcm'
        subprocess.run(['ffmpeg', '-nostdin', '-loglevel', 'error', '-f', 'lavfi', '-i',
                        'sine=frequency=660:duration=2.5', '-af', 'volume=2', str(tone)],
                       check=True, timeout=10)
        with audio.open('wb') as output:
            rec = subprocess.Popen([jump_recorder()], stdout=output)
            try:
                deadline = time.monotonic() + 10
                while audio.stat().st_size < 4096:
                    if rec.poll() is not None or time.monotonic() >= deadline:
                        raise PlaybackStopped('Jump Desktop Audio 입력 프레임 대기 시간 초과')
                    time.sleep(0.05)
                subprocess.run(['afplay', str(tone)], check=True, timeout=10)
                time.sleep(0.15)
            finally:
                if rec.poll() is None:
                    rec.terminate()
                rec.wait(timeout=5)
        if default_output() != 'Jump Desktop Audio':
            raise PlaybackStopped('시험음 재생 중 기본 출력이 변경됐습니다')
        pcm = array.array('h', audio.read_bytes())
        return coherent_tone_level(pcm[::3])  # 48 to 16 kHz for the known 660 Hz tone.


def coherent_tone_level(pcm):
    """Require the known tone in at least 90% of its 2.5-second duration."""
    block = 400  # 25 ms at 16 kHz
    phase = [2 * math.pi * 660 * i / 16000 for i in range(block)]
    sine, cosine = [math.sin(p) for p in phase], [math.cos(p) for p in phase]
    recent = deque(maxlen=100)
    for offset in range(0, len(pcm) - block + 1, block):
        part = pcm[offset:offset + block]
        real = sum(x * y for x, y in zip(part, cosine))
        imag = sum(x * y for x, y in zip(part, sine))
        tone_power = 2 * (real**2 + imag**2) / block**2
        total_power = sum(x * x for x in part) / block
        db = 10 * math.log10(max(1, tone_power) / 32768**2)
        recent.append(db if tone_power >= total_power * 0.5 and db >= LOOPBACK_MIN_DB else None)
        detected = [level for level in recent if level is not None]
        if len(detected) >= 90:
            return min(detected)
    return None


def capture_lock():
    """Take the shared YouTube / course capture lock; returns its release function."""
    sys.path.insert(0, str(FKB_LIB))
    from capture_lock import ENV, acquire
    try:
        fd = acquire()
    except RuntimeError as error:
        raise CaptureBusy(str(error)) from None

    def release():
        os.close(fd)
        os.environ.pop(ENV, None)
    return release


class AudioRoute:
    """Pick an output -> input pair that verifiably carries sound, then restore the output.

    Probe the current Jump loopback or the configured local routes while holding
    the shared capture lock. The supervised parent verifies the restored output.
    """

    def __init__(self, routes=ROUTES, hold_lock=True):
        self.routes = routes
        # The supervised recorder probes after taking the lock itself.
        self.hold_lock = hold_lock
        self.previous = None
        self.output = self.input = None
        self.levels = {}

    def __enter__(self):
        release = capture_lock() if self.hold_lock else (lambda: None)
        try:
            self.previous = default_output()
            if self.previous == 'Jump Desktop Audio' and self.routes == ROUTES:
                self.output = self.previous  # The Jump probe never changes the default.
                level = jump_loopback_level()
                self.levels['Jump Desktop Audio->Jump Desktop Audio'] = level
                if level is None:
                    raise PlaybackStopped('Jump Desktop Audio에서 시험음을 검증하지 못했습니다')
                self.input = self.previous
                return self
            problems = []
            for output, input_name in self.routes:
                try:
                    level = loopback_level(output, input_name)
                except Exception as error:
                    logger.warning('loopback probe %s -> %s failed: %s', output, input_name, error)
                    reason = str(error) if isinstance(error, PlaybackStopped) else type(error).__name__
                    problems.append(f'{output}: {reason}')
                    level = None
                self.levels[f'{output}->{input_name}'] = level
                if level is not None and level >= LOOPBACK_MIN_DB:
                    self.output, self.input = output, input_name
                    logger.info('audio route %s -> %s verified at %.1f dB (was %s)',
                                output, input_name, level, self.previous)
                    return self
            measured = ', '.join(f'{pair} {"없음" if level is None else f"{level:.0f}dB"}'
                                 for pair, level in self.levels.items())
            details = ' / '.join(problems)
            raise PlaybackStopped(f'녹음되는 소리 경로를 찾지 못했습니다 ({measured})' + (f' · {details}' if details else ''))
        except BaseException:
            self.__exit__(None, None, None)
            raise
        finally:
            release()

    def __exit__(self, *_exc):
        if self.previous and self.previous != self.output:
            try:
                set_output(self.previous)
            except Exception:
                logger.exception('could not restore audio output to %s', self.previous)


class AutoPlayer:
    def __init__(self, queue, profile_dir=None, worker_python=None):
        self.queue = queue
        self.profile_dir = Path(profile_dir or get_project_root() / 'data' / 'chrome-profile')
        self.worker_python = worker_python or sys.executable
        self._playwright = None
        self._context = None
        self._route = None
        fallback = load_config().get('transcript_fallback') or {}
        self.ui_enabled = fallback.get('ui_enabled', True) is True
        self.automated_playback = fallback.get('automated_playback', False) is True
        self.ui_reader = VisibleTranscriptReader(fallback.get('ui_timeout_seconds', 20))

    def __enter__(self):
        from playwright.sync_api import sync_playwright

        # Chrome keeps the output device it opened first, so switch before it starts.
        if self.automated_playback:
            self._route = AudioRoute().__enter__()
        try:
            self.profile_dir.mkdir(parents=True, exist_ok=True)
            self._playwright = sync_playwright().start()
            # Playwright mutes Chrome by default; the recorder needs real system audio.
            self._context = self._playwright.chromium.launch_persistent_context(
                str(self.profile_dir), channel='chrome', headless=False,
                ignore_default_args=['--mute-audio'] if self.automated_playback else [],
                args=['--autoplay-policy=no-user-gesture-required'] if self.automated_playback
                else ['--autoplay-policy=document-user-activation-required'])
        except BaseException:
            self.__exit__(None, None, None)
            raise
        return self

    def __exit__(self, *_exc):
        try:
            if self._context:
                self._context.close()
        finally:
            try:
                if self._playwright:
                    self._playwright.stop()
            finally:
                if self._route:
                    self._route.__exit__(None, None, None)

    def play(self, item, tick=lambda: False):
        """Play one video to its end while the worker records. Returns an outcome dict."""
        vid = item['video_id']
        page = self._context.pages[0] if self._context.pages else self._context.new_page()
        try:
            page.goto(f'https://www.youtube.com/watch?v={vid}', wait_until='domcontentloaded', timeout=60000)
            job = self.queue.get(vid)
            if job and job['status'] == 'ready':
                return {'status': 'ready', 'chars': len(job['transcript'] or '')}
            if self.ui_enabled and job and job['next_action'] == 'ui_transcript':
                # Pause visible media while reading text; no full playback or recorder needed.
                visible_video = page.locator('video')
                if visible_video.count():
                    visible_video.first.evaluate('(video) => video.pause()')
                if page.evaluate(WALL_JS) == 'bot_check':
                    raise refused('bot_check')
                try:
                    document, status = self.ui_reader.read(page, item, tick)
                except Exception as error:
                    document, status = None, f'ui_error:{type(error).__name__}'
                if status == 'stopped':
                    return {'status': 'stopped'}
                if document:
                    imported = self.queue.import_ui(vid, document)
                    return {'status': 'ready', 'chars': len(imported['transcript']),
                            'acquisition': 'youtube_visible_transcript'}
                self.queue.ui_unavailable(vid, status)
            elif job and job['next_action'] == 'ui_transcript' and not self.ui_enabled:
                self.queue.ui_unavailable(vid, 'ui_disabled')
            if not self.automated_playback:
                return {'status': 'deferred', 'next_action': 'playback',
                        'error': '공식 스크립트를 확보하지 못했습니다. 일반 브라우저 재생·전사가 필요합니다'}
            self._wait_for_player(page, vid)
            # The switch value updates after the click; the content end stops the
            # recorder either way, so a stuck switch is not fatal.
            for _ in range(10):
                if page.evaluate(AUTOPLAY_OFF_JS) != 'true':
                    break
                time.sleep(0.5)
            state = self._finish_pre_roll(page, vid)
        except PlaybackStopped:
            raise
        except Exception as error:
            return {'status': 'failed', 'error': f'player: {error}'}
        duration = state['duration']
        if not (isinstance(duration, (int, float)) and math.isfinite(duration) and 1 <= duration <= 21600):
            return {'status': 'failed', 'error': 'not a finite, non-live video'}
        page.evaluate(READY_AT_ZERO_JS)
        logger.info('%s: player ready at 0, %.0fs of content', vid, duration)
        seconds = min(21615, math.ceil(duration * 1.25) + 600)
        worker = Recorder(self.worker_python, vid, seconds, self._route.input, self._route.output)
        try:
            if not worker.wait_ready(READY_TIMEOUT):
                worker.stop()
                if worker.busy():
                    return {'status': 'busy', 'error': 'another capture is active'}
                # Every later video would fail the same way, so stop the session.
                raise PlaybackStopped('녹음을 시작하지 못했습니다: ' + worker.tail())
            logger.info('%s: recording, playback started', vid)
            page.evaluate("() => document.querySelector('video').play()")
            outcome = self._observe(page, vid, duration, worker, tick)
            if outcome:
                worker.stop()
                page.evaluate("() => document.querySelector('video').pause()")
                return outcome
        except PlaybackStopped:
            worker.stop()
            raise
        # Recording is over; the worker trims and transcribes.
        logger.info('%s: content ended, transcribing', vid)
        if not worker.wait_exit(TRANSCRIBE_TIMEOUT):
            worker.stop()
            return {'status': 'failed', 'error': 'transcription timed out'}
        job = self.queue.get(vid)
        if worker.returncode == 0 and job and job['status'] == 'ready':
            return {'status': 'ready', 'chars': len(job['transcript'] or '')}
        return {'status': 'failed', 'error': (job or {}).get('error') or worker.tail()}

    def _wait_for_player(self, page, vid):
        deadline = time.time() + 45
        while time.time() < deadline:
            reason = page.evaluate(WALL_JS)
            if reason:
                raise refused(reason)
            state = page.evaluate(SNAPSHOT_JS)
            if state and state['video_id'] == vid:
                return state
            time.sleep(1)
        raise RuntimeError('player did not load')

    def _finish_pre_roll(self, page, vid):
        deadline = time.time() + 300
        while time.time() < deadline:
            state = page.evaluate(SNAPSHOT_JS)
            if state and state['video_id'] == vid and not state['ad'] and math.isfinite(state['duration'] or float('nan')):
                return state
            # The transcript-panel step pauses the visible <video>, which is the ad
            # while one is showing; a paused ad never ends (2026-11-16 test).
            page.evaluate(RESUME_AD_JS)
            # The visible skip button ignores scripted clicks; use a real click.
            skip = page.locator(SKIP_AD_SELECTOR)
            try:
                if skip.count() and skip.first.is_visible():
                    skip.first.click(timeout=2000)
            except Exception:
                page.evaluate(SKIP_AD_JS)
            time.sleep(1)
        raise RuntimeError('pre-roll ad did not finish')

    def _observe(self, page, vid, duration, worker, tick):
        """Submit evidence until the content ends. Returns an outcome only on failure."""
        deadline = time.time() + duration * 1.5 + 900
        last_content, last_sent, was_interrupted, paused_since = None, 0.0, False, None

        def submit(sample):
            nonlocal last_sent
            self.queue.observe(vid, sample)
            last_sent = sample['captured_at']

        while True:
            if tick():
                return {'status': 'stopped', 'error': 'stopped by user'}
            if worker.returncode is not None:
                return {'status': 'failed', 'error': 'recorder exited: ' + worker.tail()}
            if time.time() > deadline:
                return {'status': 'failed', 'error': 'playback took too long'}
            try:
                reason = page.evaluate(WALL_JS)
                if reason:
                    raise refused(reason)
                sample = page.evaluate(SNAPSHOT_JS)
            except PlaybackStopped:
                raise
            except Exception as error:
                raise PlaybackStopped(f'Chrome 페이지가 닫혔습니다 ({error})') from None
            if not sample or sample['video_id'] != vid:
                return {'status': 'failed', 'error': 'page left the video'}
            now_interrupted = interrupted(sample)
            if not now_interrupted:
                if was_interrupted or sample['ended'] or sample['captured_at'] - last_sent >= SUBMIT_EVERY:
                    submit(sample)
                last_content, paused_since = sample, None
                if sample['ended']:
                    return None
            else:
                if not was_interrupted and last_content and last_content['captured_at'] > last_sent:
                    submit(last_content)
                if not was_interrupted or sample['captured_at'] - last_sent >= SUBMIT_EVERY:
                    submit(sample)
                if sample['ad']:
                    page.evaluate(SKIP_AD_JS)
                elif sample['paused'] and not sample['buffering']:
                    # An unexpected pause stops content like an ad; resume and cut it out.
                    paused_since = paused_since or time.time()
                    if time.time() - paused_since > 1:
                        page.evaluate("() => document.querySelector('video').play()")
            was_interrupted = now_interrupted
            time.sleep(POLL_SECONDS)


class Recorder:
    """realtime_worker.py record in cut mode, with its output captured for status."""

    def __init__(self, python, vid, seconds, capture_device=CAPTURE_INPUT, output_device=CAPTURE_OUTPUT):
        worker = Path(__file__).resolve().parent / 'realtime_worker.py'
        env = dict(os.environ)
        # fkb-rec runs `python3` for its lock and config; use this interpreter's environment.
        env['PATH'] = f'{Path(python).parent}{os.pathsep}{env.get("PATH", "")}'
        self._process = subprocess.Popen(
            [python, str(worker), 'record', vid, '--seconds', str(seconds), '--cut-interruptions',
             '--capture-device', capture_device, '--output-device', output_device],
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, env=env)
        self._lines = []
        self._ready = threading.Event()
        threading.Thread(target=self._read, daemon=True).start()

    def _read(self):
        for line in self._process.stdout:
            self._lines.append(line.rstrip())
            del self._lines[:-200]
            if 'CAPTURE_READY' in line:
                self._ready.set()
        self._ready.set()

    @property
    def returncode(self):
        return self._process.poll()

    def wait_ready(self, timeout):
        return self._ready.wait(timeout) and self._process.poll() is None

    def wait_exit(self, timeout):
        try:
            self._process.wait(timeout)
            return True
        except subprocess.TimeoutExpired:
            return False

    def busy(self):
        return any('capture is active' in line for line in self._lines)

    def stop(self):
        if self._process.poll() is None:
            self._process.terminate()
            try:
                self._process.wait(30)
            except subprocess.TimeoutExpired:
                self._process.kill()

    def tail(self):
        # fkb-rec colours its messages; keep the plain text.
        plain = [re.sub(r'\x1b\[[0-9;]*m', '', line).strip() for line in self._lines[-4:]]
        return ' | '.join(line[-160:] for line in plain if line)
