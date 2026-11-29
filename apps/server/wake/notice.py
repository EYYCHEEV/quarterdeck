import threading
import time
from collections import deque


class Limiter:
    def __init__(self, clock=time.monotonic):
        self.clock = clock
        self.lock = threading.RLock()
        self.recent = {}
        self.sent = deque()
        self.suppressed = 0
        self.started = clock()

    def tick(self, summary):
        with self.lock:
            now = self.clock()
            while self.sent and self.sent[0] <= now - 3600:
                self.sent.popleft()
            self.recent = {key: at for key, at in self.recent.items() if at > now - 600}
            if now >= self.started + 3600:
                if self.suppressed and len(self.sent) < 30:
                    summary(self.suppressed)
                    self.sent.append(now)
                    self.suppressed = 0
                self.started = now

    def send(self, key, output, summary):
        with self.lock:
            self.tick(summary)
            now = self.clock()
            if key in self.recent or len(self.sent) >= 30:
                self.suppressed = min(100000, self.suppressed + 1)
                return False
            output()
            self.recent[key] = now
            self.sent.append(now)
            return True
