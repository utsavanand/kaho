"""Windows-safe, bounded, in-memory microphone capture in a disposable process."""

import multiprocessing
import threading

SAMPLE_RATE = 16_000
MAX_SECONDS = 600


def microphone_choices():
    import sounddevice as sd

    choices = {None: "Windows default microphone"}
    for index, device in enumerate(sd.query_devices()):
        if device["max_input_channels"] < 1:
            continue
        try:
            sd.check_input_settings(device=index, samplerate=SAMPLE_RATE, channels=1, dtype="float32")
        except sd.PortAudioError:
            continue
        api = sd.query_hostapis(device["hostapi"])["name"]
        choices[index] = f"{index}: {device['name']} ({api})"
    return choices


def _record(connection, samples, count, device):
    import numpy as np
    import sounddevice as sd

    buffer = np.frombuffer(samples, dtype=np.float32)

    def callback(data, frames, _time, status):
        if status:
            raise sd.CallbackAbort
        start = count.value
        size = min(frames, len(buffer) - start)
        buffer[start:start + size] = data[:size, 0]
        count.value = start + size
        if count.value == len(buffer):
            raise sd.CallbackStop

    try:
        sd.check_input_settings(device=device, samplerate=SAMPLE_RATE, channels=1, dtype="float32")
        with sd.InputStream(device=device, samplerate=SAMPLE_RATE, channels=1, latency="high",
                            dtype="float32", callback=callback) as stream:
            connection.send(("started", ""))
            while stream.active:
                if connection.poll(0.1):
                    connection.recv()
                    break
            else:
                if count.value < len(buffer):
                    raise RuntimeError("Microphone interrupted; recording discarded.")
    except Exception as error:  # noqa: BLE001 - transport driver failures to the parent process
        message = (f"{error} Check Settings > Recording > Microphone. "
                   "Over RDP, enable microphone redirection on the connecting computer.")
        connection.send(("error", message))
    finally:
        connection.close()


class Capture:
    """Only read shared samples after the producer exits, including on timeout."""

    def __init__(self, device=None):
        context = multiprocessing.get_context("spawn")
        self.samples = context.RawArray("f", SAMPLE_RATE * MAX_SECONDS)
        self.count = context.RawValue("I", 0)
        self.connection, child = context.Pipe()
        self.child = child
        self.process = context.Process(
            target=_record, args=(child, self.samples, self.count, device), daemon=True,
        )
        self.started = False
        self.ready = False
        self.stop_count = None
        self.stop_lock = threading.Lock()

    def start(self):
        try:
            self.process.start()
            self.started = True
            self.child.close()
            if not self.connection.poll(15):
                raise RuntimeError("Microphone startup timed out. Check Windows microphone access.")
            kind, message = self.connection.recv()
            if kind != "started":
                raise RuntimeError(message)
            self.ready = True
        except BaseException:
            self.close()
            raise

    def request_stop(self):
        """Freeze the published range and signal capture without waiting for inference."""
        with self.stop_lock:
            if self.stop_count is None:
                self.stop_count = self.count.value
                try:
                    self.connection.send("stop")
                except (BrokenPipeError, OSError):
                    pass  # The producer may already have reached the recording limit.
            return self.stop_count

    def stop(self):
        import numpy as np

        try:
            end = self.request_stop()
            self.process.join(2)
            if self.process.is_alive():
                raise RuntimeError("Microphone did not stop; recording discarded. Try again.")
            while True:
                try:
                    if not self.connection.poll():
                        break
                    kind, message = self.connection.recv()
                except (EOFError, BrokenPipeError):
                    break
                if kind == "error":
                    raise RuntimeError(message)
            if self.process.exitcode != 0:
                raise RuntimeError("Microphone process exited unexpectedly; recording discarded.")
            count = self.count.value
            if not 0 <= count <= len(self.samples):
                raise RuntimeError("Invalid microphone sample count.")
            return np.frombuffer(self.samples, dtype=np.float32, count=min(count, end)).copy()
        finally:
            self.close()

    def snapshot(self, start, end):
        import numpy as np

        end = min(end, self.count.value)
        return np.frombuffer(self.samples, dtype=np.float32)[start:end].copy()

    def level(self):
        import numpy as np

        end = self.count.value
        if not end:
            return 0.0
        return float(np.max(np.abs(self.snapshot(max(0, end - 1600), end)), initial=0))

    def close(self):
        if self.started:
            if self.process.is_alive():
                self.process.terminate()
            self.process.join(2)
            if self.process.is_alive():
                self.process.kill()
                self.process.join(2)
            if self.process.is_alive():
                raise RuntimeError("Could not stop the microphone process.")
        self.connection.close()
        self.child.close()
