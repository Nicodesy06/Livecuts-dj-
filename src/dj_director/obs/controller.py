"""ObsController: connection supervision, scene state and safe scene switching.

* Supervisor thread connects, re-validates scenes after every (re)connect and
  reconnects with capped exponential backoff. Authentication failures stop
  automatic retries until the configuration changes (no password hammering).
* Scene switches go through a single-slot command queue processed by a
  dedicated thread, so the director never blocks on the network; a newer
  command replaces an unsent older one.
* Studio Mode: switches always target the **Program** scene
  (``SetCurrentProgramScene``). Preview is never touched. This is the
  documented behaviour of the auto director: what it chooses goes on air.
* Manual override detection: every program change we request is remembered
  for a short window; a ``CurrentProgramSceneChanged`` event that does not
  match is reported as an external (manual) change.
* Custom transition (0.6): a cut may carry an OBS transition (e.g. a stinger).
  It is selected right before that one cut and the transition that was
  current is put back as soon as it has finished (and in any case before the
  next cut), all on the command thread so no other cut can use it by mistake.
  0.6.1: "finished" is OBS's ``SceneTransitionEnded`` (a stinger's length is
  not reported by obs-websocket, and OBS may ignore a change made while it
  plays); the put-back is verified and retried, and the user's own transition
  is remembered, so OBS never stays on the custom one.
* Request lifecycle (0.4): a queued command replaced by a newer one, or
  dropped because of a manual change / stop, is reported as
  ``SceneSwitchCancelled``. After a timeout the request stays "expected" for
  the attribution window, so OBS applying it late is recognised as ours (late
  confirmation), not as an operator change. Every Program change is reported
  (``ProgramChanged``) for confirmed on-air statistics, and the Program scene
  is re-read every few seconds so a missed event cannot desynchronise us.
"""

from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass
from typing import Callable, Optional

from dj_director.config.schema import ObsConfig
from dj_director.core.events import (ExternalSceneChange, ObsStatusEvent, ProgramChanged,
                                     SceneSwitchCancelled, SceneSwitchConfirmed, SceneSwitchFailed)
from dj_director.obs.client import ObsAuthError, ObsClient, ObsError

log = logging.getLogger(__name__)
EXPECT_WINDOW = 3.0   # s within which a program change is attributed to our own command
POLL_PROGRAM_S = 5.0  # re-read the Program scene this often (catches missed events)
SPECIAL_MAX_S = 8.0   # without a "transition ended" event, put the user's transition back after this anyway
PUT_BACK_RETRY_S = 0.25
PUT_BACK_TRIES = 40     # 10 s of retries: covers a long stinger when OBS sends no events


@dataclass(frozen=True)
class SceneInfo:
    name: str
    uuid: str = ""


@dataclass(frozen=True)
class TransitionInfo:
    """An OBS transition and when, after the command, the picture actually changes."""
    name: str
    kind: str = ""
    duration_ms: float = 0.0
    point_ms: float = 0.0          # stinger: its transition point; fades & co: half the duration

    @property
    def lead(self) -> float:
        return self.point_ms / 1000.0


def transition_info(cur: dict, fps: float = 60.0) -> TransitionInfo:
    """TransitionInfo from a GetCurrentSceneTransition answer."""
    name = cur.get("transitionName", "") or ""
    kind = cur.get("transitionKind", "") or ""
    dur = cur.get("transitionDuration")
    dur = float(dur) if isinstance(dur, (int, float)) else 300.0
    settings = cur.get("transitionSettings") or {}
    if kind == "cut_transition":
        return TransitionInfo(name, kind, 0.0, 0.0)
    if kind == "obs_stinger_transition":
        tp = float(settings.get("transition_point", 0) or 0)
        if int(settings.get("tp_type", 0) or 0) == 1:          # given in frames
            tp = tp * 1000.0 / max(fps, 1.0)
        return TransitionInfo(name, kind, dur, tp)
    return TransitionInfo(name, kind, dur, dur / 2.0)


class ObsController:
    def __init__(self, cfg: ObsConfig, password_provider: Callable[[], str]) -> None:
        self.cfg = cfg
        self.password_provider = password_provider
        self.client = ObsClient(on_event=self._on_event, on_disconnect=self._on_disconnect)
        self.on_status: Callable[[ObsStatusEvent], None] = lambda e: None
        self.on_external_change: Callable[[ExternalSceneChange], None] = lambda e: None
        self.on_scene_renamed: Callable[[str, str], None] = lambda old, new: None
        self.on_scenes_changed: Callable[[list[SceneInfo]], None] = lambda s: None
        self.on_switch_result: Callable[[object], None] = lambda e: None
        self.on_program_changed: Callable[[ProgramChanged], None] = lambda e: None
        self._lock = threading.RLock()
        self.state = "disconnected"
        self.error = ""
        self.scenes: list[SceneInfo] = []
        self.program = ""
        self.preview = ""
        self.studio_mode = False
        self.collection = ""
        self.obs_version = ""
        self.scenes_valid = False
        self._expected: list[tuple[str, float]] = []
        self._want = False
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._supervisor: Optional[threading.Thread] = None
        self._cmd_lock = threading.Condition()
        self._cmd: Optional[tuple] = None              # (scene, correlation id, queued at, transition)
        self._transition_lock = threading.RLock()     # a special transition is current only for its cut
        self._restore_transition: Optional[tuple[str, float]] = None   # (name to put back, due)
        self._special_running = False                  # our transition started and OBS has not ended it yet
        self._special_seen = False                     # OBS reported its start: wait for its end event
        self._special_deadline = 0.0                   # put back by then even without the "ended" event
        self._special_name = ""                        # the custom transition last used
        self._normal_transition = ""                   # the user's own transition, as last seen before ours
        self._put_back_tries = 0
        self._our_sets: list[tuple[str, float]] = []   # transition changes we requested (to tell the user's)
        self.transition = ""                           # the user's current transition and its duration
        self.transition_ms = 0.0
        self._cmd_thread: Optional[threading.Thread] = None
        self.last_round_trip_ms = 0.0
        self._last_poll = 0.0

    # ------------------------------------------------------------------ lifecycle
    def start(self) -> None:
        self._want = True
        self._stop.clear()
        if self._supervisor is None or not self._supervisor.is_alive():
            self._supervisor = threading.Thread(target=self._supervise, name="obs-supervisor", daemon=True)
            self._supervisor.start()
        if self._cmd_thread is None or not self._cmd_thread.is_alive():
            self._cmd_thread = threading.Thread(target=self._command_loop, name="obs-commands", daemon=True)
            self._cmd_thread.start()
        self._wake.set()

    def stop(self) -> None:
        self._want = False
        self._stop.set()
        self._wake.set()
        with self._cmd_lock:
            old, self._cmd = self._cmd, None
            self._cmd_lock.notify_all()
        if old is not None:
            self.on_switch_result(SceneSwitchCancelled(time.monotonic(), old[0], old[1], "OBS connection stopped"))
        with self._transition_lock:
            self._put_back_transition(force=True)
        self.client.close()
        for t in (self._supervisor, self._cmd_thread):
            if t is not None:
                t.join(timeout=3)
        self._supervisor = self._cmd_thread = None
        self._set_state("disconnected")

    def update_config(self, cfg: ObsConfig) -> None:
        self.cfg = cfg
        self.reconnect_now()

    def reconnect_now(self) -> None:
        self.client.close()
        if self.state == "auth_failed":
            self.state = "disconnected"
        self._wake.set()

    @property
    def connected(self) -> bool:
        return self.client.connected and self.state == "connected"

    # ------------------------------------------------------------------ status
    def status(self) -> ObsStatusEvent:
        with self._lock:
            return ObsStatusEvent(t=time.monotonic(), connected=self.connected, state=self.state,
                                  obs_version=self.obs_version, ws_version=self.client.server_version,
                                  scene_collection=self.collection, program_scene=self.program,
                                  preview_scene=self.preview, studio_mode=self.studio_mode,
                                  scenes=tuple(s.name for s in self.scenes), error=self.error)

    def _set_state(self, state: str, error: str = "") -> None:
        with self._lock:
            self.state = state
            self.error = error
        self.on_status(self.status())

    # ------------------------------------------------------------------ supervisor
    def _supervise(self) -> None:
        backoff = 1.0
        while not self._stop.is_set():
            if self._want and not self.client.connected and self.state != "auth_failed":
                self._set_state("connecting")
                try:
                    self.client.connect(self.cfg.host, self.cfg.port, self.password_provider(),
                                        self.cfg.connect_timeout)
                    self.refresh()
                    self._set_state("connected")
                    log.info("connected to OBS %s (websocket %s)", self.obs_version,
                             self.client.server_version)
                    backoff = 1.0
                except ObsAuthError as e:
                    log.warning("OBS authentication failed: %s", e)
                    self._set_state("auth_failed", str(e))
                except (ObsError, TimeoutError, OSError) as e:
                    self.client.close()
                    self._set_state("disconnected", str(e))
                    log.info("OBS not reachable (%s); retry in %.0fs", e, backoff)
                    self._wake.wait(backoff)
                    self._wake.clear()
                    backoff = min(backoff * 2, 15.0)
                    continue
            self._wake.wait(1.0)
            self._wake.clear()
            if self.connected and time.monotonic() - self._last_poll >= POLL_PROGRAM_S:
                self._poll_program()

    def _poll_program(self) -> None:
        """Re-read Program: a change we missed is handled exactly like the event would have been."""
        self._last_poll = time.monotonic()
        try:
            lst = self.client.request("GetSceneList", timeout=self.cfg.request_timeout)
        except Exception as e:
            log.debug("program poll failed: %s", e)
            return
        name = lst.get("currentProgramSceneName", "") or ""
        self._read_transition()
        with self._lock:
            changed = bool(name) and name != self.program and self.scenes_valid
        if changed:
            log.warning("Program changed without an event (now %s): reconciling", name)
            self._on_event("CurrentProgramSceneChanged", {"sceneName": name})

    def refresh(self) -> None:
        """Re-read version, scenes, program/preview and studio mode."""
        t = self.cfg.request_timeout
        ver = self.client.request("GetVersion", timeout=t)
        lst = self.client.request("GetSceneList", timeout=t)
        studio = self.client.request("GetStudioModeEnabled", timeout=t)
        try:
            coll = self.client.request("GetSceneCollectionList", timeout=t).get(
                "currentSceneCollectionName", "")
        except ObsError:
            coll = ""
        scenes = [SceneInfo(s.get("sceneName", ""), s.get("sceneUuid", "") or "")
                  for s in reversed(lst.get("scenes", []))]   # OBS lists bottom-up
        with self._lock:
            self.obs_version = ver.get("obsVersion", "")
            self.scenes = scenes
            self.program = lst.get("currentProgramSceneName", "") or ""
            self.preview = lst.get("currentPreviewSceneName", "") or ""
            self.studio_mode = bool(studio.get("studioModeEnabled", False))
            self.collection = coll
            self.scenes_valid = True
        self._read_transition()
        self.on_scenes_changed(list(scenes))

    # ------------------------------------------------------------------ events (reader thread)
    def _on_event(self, etype: str, data: dict) -> None:
        if etype == "CurrentProgramSceneChanged":
            name = data.get("sceneName", "")
            with self._lock:
                self.program = name
                now = time.monotonic()
                self._expected = [(n, t) for n, t in self._expected if now - t < EXPECT_WINDOW]
                ours = any(n == name for n, _ in self._expected)
                if ours:
                    self._expected = [(n, t) for n, t in self._expected if n != name]
            self.on_program_changed(ProgramChanged(time.monotonic(), name, ours))
            if not ours:
                log.info("external program change -> %s", name)
                self.on_external_change(ExternalSceneChange(time.monotonic(), name))
            self.on_status(self.status())
        elif etype == "SceneTransitionStarted":
            with self._lock:
                if self._special_running and data.get("transitionName", "") == self._special_name:
                    self._special_seen = True
        elif etype in ("SceneTransitionEnded", "SceneTransitionVideoEnded"):
            self._on_transition_ended(data.get("transitionName", ""))
        elif etype == "CurrentSceneTransitionChanged":
            self._on_transition_changed(data.get("transitionName", ""))
        elif etype == "CurrentPreviewSceneChanged":
            with self._lock:
                self.preview = data.get("sceneName", "")
        elif etype == "StudioModeStateChanged":
            with self._lock:
                self.studio_mode = bool(data.get("studioModeEnabled", False))
            self.on_status(self.status())
        elif etype == "SceneNameChanged":
            old, new = data.get("oldSceneName", ""), data.get("sceneName", "")
            with self._lock:
                self.scenes = [SceneInfo(new, s.uuid) if s.name == old else s for s in self.scenes]
                if self.program == old:
                    self.program = new
            self.on_scene_renamed(old, new)
            self.on_scenes_changed(list(self.scenes))
        elif etype in ("SceneCreated", "SceneRemoved", "SceneListChanged"):
            if etype == "SceneListChanged" and "scenes" in data:
                with self._lock:
                    self.scenes = [SceneInfo(s.get("sceneName", ""), s.get("sceneUuid", "") or "")
                                   for s in reversed(data["scenes"])]
            elif etype == "SceneRemoved":
                name = data.get("sceneName", "")
                with self._lock:
                    self.scenes = [s for s in self.scenes if s.name != name]
            elif etype == "SceneCreated":
                with self._lock:
                    self.scenes = self.scenes + [SceneInfo(data.get("sceneName", ""),
                                                           data.get("sceneUuid", "") or "")]
            self.on_scenes_changed(list(self.scenes))
            self.on_status(self.status())
        elif etype == "CurrentSceneCollectionChanging":
            with self._lock:
                self.scenes_valid = False
            self.on_scenes_changed([])
            self.on_status(self.status())
        elif etype == "CurrentSceneCollectionChanged":
            # refresh off the reader thread (requests need the reader to receive responses)
            threading.Thread(target=self._safe_refresh, name="obs-refresh", daemon=True).start()
        elif etype == "ExitStarted":
            log.info("OBS is shutting down")
            with self._lock:
                self.scenes_valid = False

    def _safe_refresh(self) -> None:
        try:
            self.refresh()
            self.on_status(self.status())
        except Exception as e:
            log.warning("scene refresh failed: %s", e)

    def _on_disconnect(self, reason: str) -> None:
        with self._lock:
            self.scenes_valid = False
        log.warning("OBS disconnected: %s", reason)
        if self._want:
            self._set_state("disconnected", reason)
            self._wake.set()

    # ------------------------------------------------------------------ switching
    def scene_exists(self, name: str) -> bool:
        with self._lock:
            return any(s.name == name for s in self.scenes)

    def can_switch(self) -> bool:
        return self.connected and self.scenes_valid

    def switch_program(self, scene: str, correlation_id: int,
                       transition: Optional[TransitionInfo] = None) -> bool:
        """Queue a Program scene change, optionally through a given transition. False if not possible now."""
        if not self.can_switch() or not self.scene_exists(scene):
            return False
        with self._cmd_lock:
            old = self._cmd
            self._cmd = (scene, correlation_id, time.monotonic(), transition)
            self._cmd_lock.notify_all()
        if old is not None:
            self.on_switch_result(SceneSwitchCancelled(time.monotonic(), old[0], old[1],
                                                       "superseded by a newer cut"))
        return True

    def cancel_queued(self, reason: str) -> None:
        """Drop a command not sent yet (e.g. the operator just switched by hand)."""
        with self._cmd_lock:
            old, self._cmd = self._cmd, None
        if old is not None:
            self.on_switch_result(SceneSwitchCancelled(time.monotonic(), old[0], old[1], reason))

    # ------------------------------------------------------------------ transitions
    def transitions(self) -> list[str]:
        """Names of the transitions in OBS (for the settings page)."""
        try:
            lst = self.client.request("GetSceneTransitionList", timeout=self.cfg.request_timeout)
        except Exception as e:
            log.debug("transition list failed: %s", e)
            return []
        return [t.get("transitionName", "") for t in lst.get("transitions", []) if t.get("transitionName")]

    def probe_transition(self, name: str) -> Optional[TransitionInfo]:
        """Kind, duration and change point of a transition: selected for a moment, then put back.

        Holds the transition lock, so no cut can happen while it is selected.
        """
        if not name or not self.connected:
            return None
        t = self.cfg.request_timeout
        with self._transition_lock:
            try:
                cur = self.client.request("GetCurrentSceneTransition", timeout=t)
                prev = cur.get("transitionName", "")
                if prev != name:
                    self._set_transition(name)
                    cur = self.client.request("GetCurrentSceneTransition", timeout=t)
                    self._set_transition(prev)
                fps = 60.0
                try:
                    v = self.client.request("GetVideoSettings", timeout=t)
                    fps = float(v.get("fpsNumerator", 60)) / max(float(v.get("fpsDenominator", 1)), 1.0)
                except Exception:
                    pass
                return transition_info(cur, fps)
            except Exception as e:
                log.warning("cannot read transition %r: %s", name, e)
                return None

    def _read_transition(self) -> None:
        try:
            cur = self.client.request("GetCurrentSceneTransition", timeout=self.cfg.request_timeout)
        except Exception:
            return
        name = cur.get("transitionName", "") or ""
        heal = False
        with self._lock:
            if self._restore_transition is not None:      # not while our special one is selected
                return
            normal = self._normal_transition
            if name and name == self._special_name and normal and normal != name:
                # OBS is still on our custom transition (a put-back was lost): put the user's back
                self._restore_transition = (normal, time.monotonic())
                self._put_back_tries = 0
                heal = True
            else:
                self.transition = name
                d = cur.get("transitionDuration")
                self.transition_ms = 0.0 if cur.get("transitionKind") == "cut_transition" else (
                    float(d) if isinstance(d, (int, float)) else 300.0)
        if heal:
            log.warning("OBS still on the custom transition %r: putting %r back", name, normal)
            with self._cmd_lock:
                self._cmd_lock.notify_all()

    def _set_transition(self, name: str) -> None:
        with self._lock:
            now = time.monotonic()
            self._our_sets = [(n, t) for n, t in self._our_sets if now - t < EXPECT_WINDOW] + [(name, now)]
        self.client.request("SetCurrentSceneTransition", {"transitionName": name},
                            timeout=self.cfg.request_timeout)

    def _on_transition_ended(self, name: str) -> None:
        """OBS finished a transition: if it was our custom one, the user's can go back now."""
        with self._lock:
            r = self._restore_transition
            if r is None or not self._special_running or (name and name != self._special_name):
                return
            self._special_running = False
            if r[1] != float("inf"):
                self._restore_transition = (r[0], min(r[1], time.monotonic()))
        with self._cmd_lock:
            self._cmd_lock.notify_all()

    def _on_transition_changed(self, name: str) -> None:
        """A transition change we did not ask for is the operator's choice: respect it."""
        with self._lock:
            now = time.monotonic()
            self._our_sets = [(n, t) for n, t in self._our_sets if now - t < EXPECT_WINDOW]
            i = next((k for k, (n, _) in enumerate(self._our_sets) if n == name), None)
            if i is not None:
                del self._our_sets[i]
                return
            if not name:
                return
            log.info("transition changed in OBS -> %s", name)
            self._normal_transition = name
            if self._restore_transition is not None and self._restore_transition[1] != float("inf"):
                self._restore_transition = None         # the operator took over: nothing to put back
                self._special_running = False
                self._put_back_tries = 0

    def _put_back_transition(self, force: bool = False) -> None:
        r = self._restore_transition
        if r is None:
            return
        now = time.monotonic()
        if not force and (now < r[1] or self._waiting_end()):
            return
        name = r[0]
        ok = False
        try:
            self._set_transition(name)
            cur = self.client.request("GetCurrentSceneTransition", timeout=self.cfg.request_timeout)
            ok = (cur.get("transitionName", "") or "") == name
        except Exception as e:
            log.warning("could not put back transition %r: %s", name, e)
        with self._lock:
            if self._restore_transition is not r:          # the operator changed it meanwhile
                return
            if ok:
                self._restore_transition = None
                self._special_running = False
                self._put_back_tries = 0
                return
            self._put_back_tries += 1
            if self._put_back_tries >= PUT_BACK_TRIES:
                log.error("OBS did not take back transition %r; giving up", name)
                self._restore_transition = None
                self._special_running = False
                self._put_back_tries = 0
                return
            self._restore_transition = (name, now + PUT_BACK_RETRY_S)   # OBS ignored it (still playing?): retry
        log.info("transition %r not back yet (try %d): retrying", name, self._put_back_tries)

    def _put_back_due(self) -> Optional[float]:
        """When the user's transition is to go back (None: nothing to put back)."""
        with self._lock:
            r = self._restore_transition
            if r is None:
                return None
            return max(r[1], self._special_deadline) if self._waiting_end() else r[1]

    def _waiting_end(self) -> bool:
        """Our transition is playing and OBS reports transitions: wait for its end, not a guess."""
        return self._special_running and self._special_seen and time.monotonic() < self._special_deadline

    def _command_loop(self) -> None:
        while not self._stop.is_set():
            with self._cmd_lock:
                while self._cmd is None and not self._stop.is_set():
                    due = self._put_back_due()
                    wait = 0.5 if due is None else min(0.5, max(0.01, due - time.monotonic()))
                    self._cmd_lock.wait(wait)
                    due = self._put_back_due()
                    if self._cmd is None and due is not None and time.monotonic() >= due:
                        break
                if self._stop.is_set():
                    with self._transition_lock:
                        self._put_back_transition(force=True)
                    return
                cmd, self._cmd = self._cmd, None
            if cmd is None:
                with self._transition_lock:
                    self._put_back_transition()
                continue
            scene, cid, queued, transition = cmd
            if time.monotonic() - queued > 2.0:
                self.on_switch_result(SceneSwitchFailed(time.monotonic(), scene, cid, "command expired"))
                continue
            with self._transition_lock:
                self._switch(scene, cid, transition)

    def _switch(self, scene: str, cid: int, transition: Optional[TransitionInfo]) -> None:
        self._put_back_transition(force=True)            # never let a normal cut use a special transition
        special = False
        if transition is not None:
            try:
                prev = self.client.request("GetCurrentSceneTransition",
                                           timeout=self.cfg.request_timeout).get("transitionName", "") or ""
                with self._lock:
                    normal = self._normal_transition
                if prev == transition.name and normal and normal != transition.name:
                    prev = normal                       # still on ours from an earlier cut: the user's is known
                if prev and prev != transition.name:
                    with self._lock:
                        self._normal_transition = prev
                        self._special_name = transition.name
                        self._restore_transition = (prev, float("inf"))  # before: the poll must not adopt it
                        self._special_running = True
                        self._special_seen = False
                        self._put_back_tries = 0
                    special = True
                    self._set_transition(transition.name)
            except Exception as e:
                log.warning("custom transition %r not used: %s", transition.name, e)
        with self._lock:
            uuid = next((s.uuid for s in self.scenes if s.name == scene), "")
            self._expected.append((scene, time.monotonic()))
        data = {"sceneUuid": uuid} if uuid else {"sceneName": scene}
        t0 = time.perf_counter()
        try:
            self.client.request("SetCurrentProgramScene", data, timeout=self.cfg.request_timeout)
            rt = (time.perf_counter() - t0) * 1000
            if special:
                self._arm_put_back(transition, ran=True)
            self.last_round_trip_ms = rt
            self.on_switch_result(SceneSwitchConfirmed(time.monotonic(), scene, cid, rt))
        except TimeoutError as e:
            # OBS may still apply it: keep it "expected" so a late change is not taken for the operator
            if special:
                self._arm_put_back(transition, ran=True)
            log.warning("scene switch to %s timed out: %s", scene, e)
            self.on_switch_result(SceneSwitchFailed(time.monotonic(), scene, cid, f"timed out: {e}"))
        except Exception as e:
            with self._lock:
                self._expected = [(n, t) for n, t in self._expected if n != scene]
            if special:
                self._arm_put_back(transition, ran=False)
            log.warning("scene switch to %s failed: %s", scene, e)
            self.on_switch_result(SceneSwitchFailed(time.monotonic(), scene, cid, str(e)))

    def _arm_put_back(self, transition: TransitionInfo, ran: bool) -> None:
        """After the cut: put the user's transition back once OBS says ours ended (or by the deadline)."""
        now = time.monotonic()
        with self._lock:
            r = self._restore_transition
            if r is None or r[1] != float("inf"):
                return
            dur = max(transition.duration_ms / 1000.0, 0.3)
            if not ran:
                self._special_running = False
                self._restore_transition = (r[0], now)
                return
            self._special_deadline = now + dur + SPECIAL_MAX_S
            self._restore_transition = (r[0], now + (0.0 if not self._special_running else dur + 0.3))

    # ------------------------------------------------------------------ one-shot test (wizard)
    @staticmethod
    def test_connection(host: str, port: int, password: str, timeout: float = 4.0) -> tuple[bool, str, list[str]]:
        c = ObsClient()
        try:
            c.connect(host, port, password, timeout)
            ver = c.request("GetVersion", timeout=timeout)
            lst = c.request("GetSceneList", timeout=timeout)
            names = [s.get("sceneName", "") for s in reversed(lst.get("scenes", []))]
            return True, f"OBS {ver.get('obsVersion', '?')} (websocket {c.server_version})", names
        except ObsAuthError as e:
            return False, str(e), []
        except Exception as e:
            return False, str(e), []
        finally:
            c.close()
