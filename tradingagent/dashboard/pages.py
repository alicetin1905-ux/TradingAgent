"""Dashboard live op GitHub Pages.

De pagina zelf (tradingagent/dashboard/static) staat op GitHub Pages. De draaiende bot
schrijft elke paar minuten de actuele status als state.json naar een aparte branch
(standaard `dashboard-data`). Die branch heeft altijd precies 1 commit (force-push),
zodat je repo niet volloopt. De pagina op github.io leest state.json via de GitHub API.

Pushen gebeurt met git op je Mac en dus met de inlog die git daar al heeft
(macOS-sleutelhanger). Doe de eerste keer `python -m tradingagent pages-publish` in de
terminal om in te loggen; daarna gaat het vanzelf op de achtergrond.
"""
from __future__ import annotations

import json
import logging
import os
import subprocess
import threading
import time
from pathlib import Path

from ..config import Config
from .server import build_state

log = logging.getLogger(__name__)
REPO_ROOT = Path(__file__).resolve().parents[2]


def _git(cwd: Path, *args: str, interactive: bool = False, timeout: int = 90) -> str:
    env = dict(os.environ)
    if not interactive:   # op de achtergrond nooit blijven hangen op een wachtwoordvraag
        env["GIT_TERMINAL_PROMPT"] = "0"
    r = subprocess.run(["git", *args], cwd=cwd, env=env, timeout=timeout, text=True,
                       stdout=subprocess.PIPE, stderr=subprocess.PIPE if not interactive else None)
    if r.returncode != 0:
        raise RuntimeError(f"git {' '.join(args[:2])}: {(r.stderr or '').strip()[-300:]}")
    return (r.stdout or "").strip()


class PagesPublisher:
    def __init__(self, cfg: Config, db_path: Path | None = None, workdir: Path | None = None):
        self.cfg = cfg
        self.db_path = Path(db_path or cfg.db_path)
        self.workdir = Path(workdir or Path(cfg.data_dir) / "pages-git")
        self.interval_ms = int(cfg.pages.interval_minutes * 60_000)
        self._last = 0
        self._thread: threading.Thread | None = None
        self._last_error = None

    # ---------- publiceren ----------
    def remote_url(self) -> str:
        return self.cfg.pages.remote_url or _git(REPO_ROOT, "remote", "get-url", "origin")

    def _prepare(self) -> None:
        w = self.workdir
        if not (w / ".git").exists():
            w.mkdir(parents=True, exist_ok=True)
            _git(w, "init", "-q")
            _git(w, "config", "user.name", "TradingAgent bot")
            _git(w, "config", "user.email", "tradingagent-bot@users.noreply.github.com")
            _git(w, "remote", "add", "origin", self.remote_url())
        else:
            _git(w, "remote", "set-url", "origin", self.remote_url())
        _git(w, "checkout", "-q", "-B", self.cfg.pages.branch)

    def publish(self, interactive: bool = False) -> None:
        """Schrijft state.json en force-pusht 1 commit naar de data-branch."""
        self._prepare()
        state = build_state(self.cfg, self.db_path)
        state["published_at"] = int(time.time() * 1000)
        (self.workdir / "state.json").write_text(json.dumps(state, default=str, separators=(",", ":")))
        (self.workdir / "README.md").write_text(
            "Automatisch bijgewerkt door de TradingAgent-bot: data voor het dashboard op GitHub Pages.\n")
        _git(self.workdir, "add", "state.json", "README.md")
        has_head = subprocess.run(["git", "rev-parse", "-q", "--verify", "HEAD"], cwd=self.workdir,
                                  stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode == 0
        _git(self.workdir, "commit", "-q", *(["--amend"] if has_head else []), "-m", "dashboard-status")
        _git(self.workdir, "push", "-q", "-f", "origin", f"HEAD:refs/heads/{self.cfg.pages.branch}",
             interactive=interactive)

    def _run(self) -> None:
        try:
            self.publish()
            if self._last_error:
                log.info("GitHub Pages: publiceren werkt weer")
            self._last_error = None
        except Exception as e:
            msg = str(e)
            if msg != self._last_error:   # dezelfde fout niet elke 2 minuten opnieuw loggen
                log.warning("GitHub Pages: publiceren mislukt (%s). Eerste keer? Draai "
                            "'python -m tradingagent pages-publish' in de terminal om in te loggen.", msg)
            self._last_error = msg

    def maybe_publish(self, now_ms: int | None = None) -> bool:
        """Start op de achtergrond een publicatie als het interval voorbij is (blokkeert de bot nooit)."""
        now_ms = now_ms or int(time.time() * 1000)
        if now_ms - self._last < self.interval_ms or (self._thread and self._thread.is_alive()):
            return False
        self._last = now_ms
        self._thread = threading.Thread(target=self._run, daemon=True, name="pages-publisher")
        self._thread.start()
        return True


def pages_url(remote: str) -> str | None:
    """https://github.com/eigenaar/Repo(.git) of git@github.com:eigenaar/Repo.git -> Pages-adres."""
    import re
    m = re.search(r"github\.com[:/]([^/]+)/([^/]+?)(?:\.git)?/?$", remote)
    return f"https://{m.group(1).lower()}.github.io/{m.group(2)}/" if m else None
