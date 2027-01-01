# -*- coding: utf-8 -*-
"""The watcher: polls processes, runs countdowns, launches apps, manages the VR session."""

import logging
import os
import re
import signal
import threading
import time

from vr_autolauncher import config, osdeps
from vr_autolauncher.i18n import t

log = logging.getLogger("engine")

# Tray states
ST_WAITING = "waiting"
ST_DETECTED = "detected"
ST_ACTIVE = "active"
ST_CLOSED = "closed"

IDLE, PENDING, DONE = "idle", "pending", "done"

KEEP_ALIVE_GRACE = 20   # seconds a fresh launch gets to show up as a process
RETURN_WINDOW = 90      # seconds after VR came back in which an app that was just quitting is started again
KEEP_ALIVE_MAX = 5      # restarts per trigger window, so a broken app can't loop forever
FORCE_KILL_DELAY = 3    # seconds a force-closed app gets to obey SIGTERM before SIGKILL
MONADO_PROCESS = "monado-service"  # Monado runtime (OpenXR), used instead of SteamVR


# By default a running monado-service is a VR session. It may be socket-activated though, and then
# any Proton game that loads xrizer (OpenVR -> OpenXR) wakes it, even a flat one. The config can
# name VR programs, one of which has to run too: session.monado_requires, e.g. ["vrchat", "wayvr"].
MONADO_REQUIRES = ()


def monado_requires(cfg):
    """Process names from session.monado_requires, normalized like every other process name."""
    value = (cfg.get("session") or {}).get("monado_requires") or MONADO_REQUIRES
    return tuple(osdeps.normalize_name(n) for n in ([value] if isinstance(value, str) else value))


def process_names(procs):
    """(all process names, the names of processes not started with --no-vr)"""
    return (set().union(*(p.names for p in procs)),
            set().union(*(p.names for p in procs if not p.no_vr)))


def detect_runtime(names, requires=MONADO_REQUIRES, vr_names=None):
    """Which VR runtime runs ("steamvr", "monado" or None) and the process names to match
    against. Monado stands in for SteamVR: its service is both the server and the compositor,
    so "vrserver"/"vrcompositor" conditions count as met while it runs."""
    if MONADO_PROCESS in names and "vrserver" not in names:
        if requires and not any(r in (names if vr_names is None else vr_names) for r in requires):
            return None, names  # Monado woken by a flat game, not a VR session
        return "monado", names | {"vrserver", "vrcompositor"}
    if "vrserver" in names:
        return "steamvr", names
    return None, names


def configured_runtime():
    """The runtime VR would start with right now, read from the OpenVR/OpenXR registrations
    (what `vr-mode` switches): OpenVR pointed at xrizer/OpenComposite or OpenXR pointed at
    Monado means Monado, anything else SteamVR. Used only to pick what to show while no VR
    runs; a running runtime always wins (detect_runtime)."""
    home = os.path.expanduser("~")
    try:
        with open(os.path.join(home, ".config/openvr/openvrpaths.vrpath"), encoding="utf-8") as f:
            text = f.read().lower()
        if "xrizer" in text or "opencomposite" in text:
            return "monado"
    except OSError:
        pass
    try:
        with open(os.path.join(home, ".config/openxr/1/active_runtime.json"), encoding="utf-8") as f:
            if "monado" in f.read().lower():
                return "monado"
    except OSError:
        pass
    return "steamvr"


def _matches(proc, patterns):
    return any(p in proc.names or p in proc.path for p in patterns)


class AppState:
    def __init__(self):
        self.phase = IDLE
        self.deadline = 0.0
        self.launched = False   # launched by us during the current "when" window
        self.launched_at = 0.0
        self.restarts = 0
        self.popen = None
        self.close_deadline = 0.0   # set while waiting out close_delay
        self.returned_at = 0.0      # when the trigger came back during that wait
        # Force-closed by the user: stay down (no launch, no keep-alive) until the
        # trigger window ends or the user starts it again.
        self.suppressed = False


class Engine:
    def __init__(self, config_path=config.CONFIG_FILE):
        self.config_path = config_path
        self.cfg = config.load(config_path)
        self._cfg_mtime = self._mtime()
        self.apps = {}
        self._lock = threading.RLock()
        self._stop = threading.Event()
        self._listeners = []
        self._names_up = set()
        self._procs = []
        self._next_scan = 0.0
        self.session_up = False
        self._closed_until = 0.0
        self._paused_pids = set()
        self._inhibitor = osdeps.IdleInhibitor()
        self._children = []  # Popen objects to reap
        self._compositor_pids = set()
        self.runtime = None  # "steamvr", "monado" or None (no VR running)

    # --- public API (thread-safe) -------------------------------------------

    def add_listener(self, fn):
        self._listeners.append(fn)

    def run(self):
        log.info("Engine started, config: %s", self.config_path)
        while not self._stop.is_set():
            try:
                self._tick()
            except Exception:
                log.exception("Watcher error")
            self._emit()
            self._stop.wait(1.0)
        self._shutdown()

    def stop(self):
        self._stop.set()

    def status(self):
        """(state, text) for the tray."""
        with self._lock:
            now = time.monotonic()
            pending = [(st.deadline, name) for name, st in self.apps.items() if st.phase == PENDING]
            if pending and not self.cfg["paused"]:
                deadline, name = min(pending)
                return ST_DETECTED, t("countdown", app=name, n=max(1, int(round(deadline - now))))
            if self.cfg["paused"]:
                return (ST_ACTIVE if self.session_up else ST_WAITING), t("paused")
            if self.session_up:
                return ST_ACTIVE, t("active", rt=config.RUNTIME_LABELS.get(self.runtime, "VR"))
            if now < self._closed_until:
                return ST_CLOSED, t("closed")
            return ST_WAITING, t("waiting")

    def app_list(self):
        """[(name, enabled, phase)] in config order."""
        with self._lock:
            return [(a["name"], a["enabled"], self.apps.get(config.app_key(a), AppState()).phase)
                    for a in self.cfg["apps"]]

    def app_states(self):
        """[{key, name, runtime, enabled, phase, running}] in config order, for the tray and
        the window. `key` (config.app_key) is what the other calls take."""
        with self._lock:
            out = []
            for a in self.cfg["apps"]:
                key = config.app_key(a)
                st = self.apps.get(key) or AppState()
                out.append({"key": key, "name": a["name"], "runtime": a["runtime"],
                            "enabled": a["enabled"], "phase": st.phase,
                            "running": self._is_running(a, st)})
            return out

    def snapshot(self):
        """Process names seen on the last scan and whether a VR session is up."""
        with self._lock:
            return set(self._names_up), self.session_up

    def last_processes(self):
        with self._lock:
            return list(self._procs)

    @property
    def paused(self):
        return self.cfg["paused"]

    def set_paused(self, paused):
        with self._lock:
            try:
                config.set_paused(paused, self.config_path)
            except (OSError, ValueError) as e:
                log.error("Could not save config: %s", e)
            self._reload(force=True)
            log.info("Auto-launch %s", "paused" if paused else "resumed")
        self._emit()

    def shown_runtime(self):
        """The runtime that runs now, else the one VR would start with."""
        return self.runtime or configured_runtime()

    def set_enabled(self, key, enabled):
        with self._lock:
            try:
                config.set_app_enabled(key, enabled, self.config_path)
            except (OSError, ValueError) as e:
                log.error("Could not save config: %s", e)
            self._reload(force=True)
        self._emit()

    def launch_now(self, key):
        """Start an app right now. "launched"/"skipped"/"missing"/"failed", None if unknown."""
        with self._lock:
            app = self._app(key)
            if app is None:
                return None
            st = self.apps.setdefault(config.app_key(app), AppState())
            st.suppressed = False
            self._procs = osdeps.list_processes()
            result = self._launch(app, st, manual=True)
            # Started by hand outside its trigger window: there is nothing to close it
            # with later, and the next tick must not treat it as "trigger gone".
            st.launched = st.launched and self._wanted(app)
            self._next_scan = 0.0
        self._emit()
        return result

    def _terminate_now(self, app, st):
        """SIGTERM our own child (if any) plus anything matching "running" - even a copy
        we never started ourselves, e.g. a program SteamVR autolaunches on its own.
        Returns the set of pids signalled.
        """
        pids = set()
        if st.popen is not None and st.popen.poll() is None and not osdeps.IS_WINDOWS:
            try:  # a session leader (see osdeps.spawn): take its whole group down
                os.killpg(st.popen.pid, signal.SIGTERM)
                pids.add(st.popen.pid)
            except OSError:
                pass
        for proc in self._procs:
            if app["running"] and _matches(proc, app["running"]) and osdeps.terminate(proc.pid):
                pids.add(proc.pid)
        return pids

    def force_close(self, key):
        """Kill an app now and keep it down until the VR session ends or it is started again.

        SIGTERM at once, SIGKILL for whatever is still alive FORCE_KILL_DELAY seconds later
        (some programs, e.g. ones with no window left to close, ignore SIGTERM outright).
        Returns the number of processes signalled (0: nothing to close).
        """
        with self._lock:
            app = self._app(key)
            if app is None:
                return 0
            key, name = config.app_key(app), app["name"]
            st = self.apps.setdefault(key, AppState())
            self._procs = osdeps.list_processes()
            pids = self._terminate_now(app, st)
            st.suppressed, st.phase, st.launched, st.popen, st.restarts = True, DONE, False, None, 0
            self._procs = [p for p in self._procs if p.pid not in pids]
            self._next_scan = 0.0
        if pids:
            timer = threading.Timer(FORCE_KILL_DELAY, self._kill_leftovers, args=(name, pids))
            timer.daemon = True
            timer.start()
            self._notify(t("app_force_closed", app=name))
        else:
            self._notify(t("app_nothing_to_close", app=name))
        log.info("Force-closed %s (%d process(es)); stays down until the session ends or it is "
                 "started again", name, len(pids))
        self._emit()
        return len(pids)

    def toggle_running(self, key):
        """The ✕ / ▶ button: force-close a running app, start a stopped one.

        "closed", or launch_now()'s result; None if the app is not in the saved config.
        """
        with self._lock:
            app = self._app(key)
            if app is None:
                return None
            key = config.app_key(app)
            self._procs = osdeps.list_processes()
            running = self._is_running(app, self.apps.setdefault(key, AppState()))
        if running:
            self.force_close(key)
            return "closed"
        return self.launch_now(key)

    def restart(self, key):
        """The ⟳ button: close an app and start it again once it is gone.

        Waits in the background; returns False if the app is not in the saved config.
        """
        with self._lock:
            app = self._app(key)
            if app is None:
                return False
            key, name = config.app_key(app), app["name"]
            st = self.apps.setdefault(key, AppState())
            self._procs = osdeps.list_processes()
            pids = self._terminate_now(app, st)
            child = st.popen
            # Keep keep_alive / the trigger from starting a second copy while it shuts down.
            st.suppressed, st.phase, st.launched, st.popen, st.restarts = True, DONE, False, None, 0
            self._procs = [p for p in self._procs if p.pid not in pids]
        log.info("Restarting %s (%d process(es))", name, len(pids))
        self._notify(t("app_restarting", app=name))
        thread = threading.Thread(target=self._start_when_gone, args=(key, name, pids, child),
                                  daemon=True)
        thread.start()
        self._emit()
        return True

    def _start_when_gone(self, key, name, pids, child):
        def gone():
            if child is not None:
                child.poll()  # reap our own child, or its zombie still looks "running"
            return not any(osdeps.pid_alive(p) for p in pids)

        deadline = time.monotonic() + FORCE_KILL_DELAY
        while not gone() and time.monotonic() < deadline:
            time.sleep(0.2)
        if not gone():
            self._kill_leftovers(name, pids)
            for _ in range(10):
                if gone():
                    break
                time.sleep(0.2)
        time.sleep(0.5)  # let a killed program release its sockets/locks
        result = self.launch_now(key)
        if result in ("missing", "failed"):
            self._notify(t("app_" + result, app=name))

    def test_launch(self, raw_app):
        """Launch an app entry as currently edited (maybe unsaved) in the settings window.

        Returns "launched", "skipped", "missing" or "failed".
        """
        app = config.normalize_app(raw_app)
        with self._lock:
            self._procs = osdeps.list_processes()
            return self._launch(app, AppState(), manual=True)

    def reload(self):
        with self._lock:
            self._reload(force=True)
        self._emit()

    # --- internals ----------------------------------------------------------

    def _emit(self):
        for fn in self._listeners:
            try:
                fn()
            except Exception:
                log.exception("Listener error")

    def _mtime(self):
        try:
            return os.path.getmtime(self.config_path)
        except OSError:
            return 0.0

    def _reload(self, force=False):
        mtime = self._mtime()
        if not force and mtime == self._cfg_mtime:
            return
        self._cfg_mtime = mtime
        self.cfg = config.load(self.config_path)
        log.info("Config reloaded")

    def _app(self, key):
        """By config.app_key; a plain name also finds a runtime-specific entry (the one
        for the running runtime first), for callers that only know names."""
        apps = self.cfg["apps"]
        found = next((a for a in apps if config.app_key(a) == key), None)
        if found is None:
            named = [a for a in apps if a["name"] == key]
            found = next((a for a in named if a["runtime"] == self.runtime), None) \
                or (named[0] if named else None)
        return found

    def _kill_leftovers(self, name, pids):
        for pid in pids:
            if osdeps.pid_alive(pid) and osdeps.kill(pid):
                log.warning("%s: pid %d ignored SIGTERM, killed", name, pid)

    def _wanted(self, app):
        if app["runtime"] != "any" and app["runtime"] != self.runtime:
            return False
        check = any if app["trigger"] == "any" else all
        return app["enabled"] and bool(app["when"]) and check(p in self._names_up for p in app["when"])

    def _tick(self):
        with self._lock:
            now = time.monotonic()
            self._children = [p for p in self._children if p.poll() is None]
            due = any(st.phase == PENDING and now >= st.deadline for st in self.apps.values())
            if now < self._next_scan and not due:
                return
            self._next_scan = now + self.cfg["check_interval"]
            self._reload()

            self._procs = osdeps.list_processes()
            names, vr_names = process_names(self._procs)
            self.runtime, self._names_up = detect_runtime(names, monado_requires(self.cfg), vr_names)

            self._update_session()
            self._check_compositor_restart()
            for app in self.cfg["apps"]:
                self._update_app(app, now)
            # Forget apps removed from the config.
            keys = {config.app_key(a) for a in self.cfg["apps"]}
            for key in list(self.apps):
                if key not in keys:
                    del self.apps[key]

    def _check_compositor_restart(self):
        """A new vrcompositor process appeared while an old one existed before (or the old
        one died and a new one started between scans): restart the apps that ask for it."""
        pids = {p.pid for p in self._procs if "vrcompositor" in p.names}
        restarted = bool(self._compositor_pids) and bool(pids) and not (pids & self._compositor_pids)
        if pids:
            self._compositor_pids = pids
        elif "vrserver" not in self._names_up:
            self._compositor_pids = set()  # SteamVR fully closed: the next start is not a restart
        if not restarted or self.cfg["paused"]:
            return
        for app in self.cfg["apps"]:
            st = self.apps.get(config.app_key(app))
            if not app["restart_with_compositor"] or st is None or st.suppressed:
                continue
            if self._is_running(app, st):
                log.warning("%s: SteamVR compositor restarted, restarting it too", app["name"])
                self.restart(config.app_key(app))

    def _update_app(self, app, now):
        st = self.apps.setdefault(config.app_key(app), AppState())
        if self.cfg["paused"]:
            # Stop countdowns, but don't treat it as "VR closed" (no close_on_exit).
            if st.phase == PENDING:
                st.phase = IDLE
            return
        if not self._wanted(app):
            if st.phase == DONE and app["close_on_exit"] and (st.launched or self._is_running(app, st)):
                if app["close_delay"]:
                    if not st.close_deadline:
                        st.close_deadline = now + app["close_delay"]
                        log.info("%s: conditions gone, closing in %ss",
                                 app["name"], app["close_delay"])
                    if now < st.close_deadline:
                        return  # keep the state so we still know what to close
                self._close(app, st)
            if st.phase != IDLE:
                log.info("%s: conditions gone, reset", app["name"])
            st.phase, st.launched, st.popen, st.restarts = IDLE, False, None, 0
            st.suppressed, st.close_deadline, st.returned_at = False, 0.0, 0.0
            return

        if st.close_deadline:  # trigger came back during the wait
            log.info("%s: conditions are back, not closing", app["name"])
            st.close_deadline = 0.0
            st.returned_at = now
        if st.suppressed:
            return

        # VR was restarted within close_delay. An app that ends by itself with VR (Base Station
        # Manager: puts the stations to sleep, then quits with code 0) is gone by now or still on
        # its way out; for the new session it has to be started again.
        if st.returned_at:
            if now - st.returned_at > RETURN_WINDOW:
                st.returned_at = 0.0
            elif st.phase == DONE and not self._is_running(app, st):
                log.info("%s quit while VR was restarting, starting it again", app["name"])
                st.returned_at = 0.0
                st.phase, st.launched, st.popen = IDLE, False, None

        if st.phase == DONE and app["keep_alive"] and st.launched \
                and now - st.launched_at > KEEP_ALIVE_GRACE and not self._is_running(app, st):
            if st.popen is not None and st.popen.poll() == 0:
                # A clean exit is not a crash. SteamVR's quit event closes overlays this way
                # while vrserver is still up, and a restarted overlay relaunches SteamVR.
                st.launched = False
                log.info("%s closed normally, not restarting", app["name"])
            elif st.restarts < KEEP_ALIVE_MAX:
                st.restarts += 1
                st.phase, st.deadline = PENDING, now + 3
                log.warning("%s exited, restarting (%d/%d)", app["name"], st.restarts, KEEP_ALIVE_MAX)
            else:
                st.launched = False
                log.error("%s keeps exiting, giving up until next session", app["name"])

        if st.phase == IDLE:
            st.phase = PENDING
            st.deadline = now + app["delay"]
            log.info("%s: %s detected, launching in %ss", app["name"],
                     (" + " if app["trigger"] == "all" else " / ").join(app["when"]), app["delay"])
        if st.phase == PENDING and now >= st.deadline:
            self._launch(app, st)

    def _is_running(self, app, st):
        if st.popen is not None and st.popen.poll() is None and not osdeps.is_url(app["command"]):
            return True
        return bool(app["running"]) and any(_matches(p, app["running"]) for p in self._procs)

    def _launch(self, app, st, manual=False):
        st.phase = DONE
        name = app["name"]
        if app["running"] and any(_matches(p, app["running"]) for p in self._procs):
            log.info("%s is already running, not launching", name)
            if manual:
                self._notify(t("app_skipped", app=name))
            return "skipped"

        command = app["command"].strip()
        app_log = os.path.join(osdeps.state_dir(), "apps", re.sub(r"[^\w.-]+", "_", name) + ".log")
        try:
            if osdeps.is_url(command):
                popen = osdeps.open_url(command, app_log, app["env"])
            else:
                argv = osdeps.expand_command(command)
                if argv is None:
                    log.warning("%s: program not found: %s", name, command)
                    self._notify(t("app_missing", app=name))
                    return "missing"
                popen = osdeps.spawn(argv, app_log, app["env"])
        except Exception as e:
            log.error("%s: launch failed: %s", name, e)
            self._notify(t("app_failed", app=name))
            return "failed"

        st.launched, st.popen, st.launched_at = True, popen, time.monotonic()
        if popen is not None:
            self._children.append(popen)
        log.info("Launched %s: %s", name, command)
        self._notify(t("app_launched", app=name))
        return "launched"

    def _close(self, app, st):
        """Same termination as force_close (SIGTERM now, SIGKILL later if needed), used
        when close_on_exit fires automatically instead of the user clicking a button."""
        pids = self._terminate_now(app, st)
        if pids:
            log.info("Closing %s (%d process(es))", app["name"], len(pids))
            self._notify(t("app_closed", app=app["name"]))
            timer = threading.Timer(FORCE_KILL_DELAY, self._kill_leftovers, args=(app["name"], pids))
            timer.daemon = True
            timer.start()

    def _update_session(self):
        session = self.cfg["session"]
        up = bool(session["processes"]) and all(p in self._names_up for p in session["processes"])

        if up and not self.session_up:
            self.session_up = True
            log.info("VR session started")
            if session["inhibit_idle"] and self._inhibitor.start("VR session in progress"):
                log.info("Screen blanking/suspend inhibited")
            for cmd in session["on_start"]:
                self._hook(cmd)
        elif not up and self.session_up:
            self._end_session()
            self._closed_until = time.monotonic() + 3

        if self.session_up and session["pause_processes"]:
            for proc in self._procs:
                if proc.pid not in self._paused_pids and _matches(proc, session["pause_processes"]):
                    if osdeps.suspend(proc.pid, True):
                        self._paused_pids.add(proc.pid)
                        log.info("Paused pid %d (%s)", proc.pid, ", ".join(sorted(proc.names)))

    def _end_session(self):
        self.session_up = False
        log.info("VR session ended")
        self._inhibitor.stop()
        for pid in self._paused_pids:
            osdeps.suspend(pid, False)
        if self._paused_pids:
            log.info("Resumed %d paused process(es)", len(self._paused_pids))
        self._paused_pids.clear()
        for cmd in self.cfg["session"]["on_stop"]:
            self._hook(cmd)

    def _hook(self, cmd):
        try:
            self._children.append(osdeps.run_hook(cmd))
            log.info("Ran hook: %s", cmd)
        except Exception as e:
            log.error("Hook failed (%s): %s", cmd, e)

    def _notify(self, body):
        if self.cfg["notifications"]:
            osdeps.notify("VR Auto Launcher", body, icon="vr-autolauncher")

    def _shutdown(self):
        # Never leave paused processes frozen or the inhibitor running behind us.
        with self._lock:
            if self.session_up:
                self._end_session()
        log.info("Engine stopped")
