"""Standalone selection-edit gesture; no native hooks or timers in this state machine."""


class SelectionGesture:
    def __init__(self, clock, foreground, emit):
        self.clock, self.foreground, self.emit = clock, foreground, emit
        self.key = "shift_r"
        self.pressed = set()
        self.pending = None
        self.active = False

    def cancel(self):
        if self.active:
            self.emit(("selection_cancel", None))
        self.pending, self.active = None, False

    def press(self, key):
        if key in self.pressed:
            return
        self.pressed.add(key)
        if self.pressed == {self.key}:
            self.pending = (self.clock(), self.foreground())
        else:
            self.cancel()

    def release(self, key):
        self.pressed.discard(key)
        if key == self.key:
            if self.active:
                self.emit(("selection_stop", None))
            self.pending, self.active = None, False

    def tick(self, ready):
        if not self.pending:
            return
        started, target = self.pending
        if not target or target != self.foreground():
            self.cancel()
        elif not self.active and self.clock() - started >= 0.4:
            if ready:
                self.active = True
                self.emit(("selection_prepare", target))
            else:
                self.pending = None
