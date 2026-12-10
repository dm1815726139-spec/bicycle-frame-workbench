"""Visible build progress: one event per modelling stage, for the workbench console and overlays."""
import json
import time
from pathlib import Path


class Trace:
    """Append-only build log that a UI can follow while the kernel works."""

    def __init__(self, path=None):
        self.path = Path(path) if path else None
        self.started = time.time()
        self.events = []
        if self.path:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self.path.write_text("", encoding="utf-8")

    def emit(self, stage, detail="", **more):
        event = {"t": round(time.time() - self.started, 3), "stage": stage,
                 "detail": str(detail)[:400], **more}
        self.events.append(event)
        if self.path:
            try:
                with self.path.open("a", encoding="utf-8") as stream:
                    stream.write(json.dumps(event, ensure_ascii=False) + "\n")
            except OSError:
                pass
        if self.on_event:
            self.on_event(event)
        return event

    on_event = None

    def step(self, stage, detail, function):
        """Run one stage, reporting start/finish/failure without hiding the error."""
        self.emit(stage, detail, state="start")
        began = time.time()
        try:
            value = function()
        except Exception as exc:
            self.emit(stage, detail, state="failed", seconds=round(time.time() - began, 3),
                      error=f"{type(exc).__name__}: {exc}"[:300])
            raise
        self.emit(stage, detail, state="done", seconds=round(time.time() - began, 3))
        return value

    def summary(self):
        done = [event for event in self.events if event.get("state") == "done"]
        return {"events": len(self.events), "stages": len(done),
                "seconds": round(time.time() - self.started, 2),
                "failed": [event["stage"] for event in self.events if event.get("state") == "failed"]}
