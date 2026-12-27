"""Windows microphone owner. Only raw 32 ms input blocks cross the private pipe."""
from __future__ import annotations

import logging
import multiprocessing
import time

from .microphone import Microphone


def _capture(pipe, device):
    """No model, files or shared application configuration in this process."""
    try:
        while pipe.recv() == "open":
            with Microphone({"input_device": device}) as mic:
                pipe.send(("opened", mic.input_latency))
                while True:
                    # Stop capture on a wedged client as well as on explicit close.
                    if not pipe.poll(4.):
                        return
                    command = pipe.recv()
                    if command == "close":
                        break
                    if command != "read":
                        return
                    samples, gap = mic.read()
                    pipe.send(("pcm", samples, gap, mic.block_end, mic.backlogged,
                               mic.loss if gap else "", mic.longest_gap))
                    mic.longest_gap = 0.
                    del samples
            del mic
            pipe.send(("closed",))
    except (EOFError, BrokenPipeError, ConnectionResetError):
        pass
    except Exception as exc:
        try:
            pipe.send(("error", type(exc).__name__))
        except OSError:
            pass
    finally:
        pipe.close()


class CaptureWorker:
    """Keep a warm interpreter between turns, closing the device for each pause."""

    def __init__(self, cfg):
        self.device = cfg["input_device"]
        self.pipe = self.process = None
        self.input_latency = self.longest_gap = 0.
        self.block_end = None
        self._queued = False
        self.loss = ""

    def shutdown(self):
        if self.pipe is not None:
            self.pipe.close()
            self.pipe = None
        if self.process is not None:
            self.process.join(.6)
            if self.process.is_alive():
                self.process.terminate()
                self.process.join(1.)
            if self.process.is_alive():
                raise TimeoutError("Capture worker did not exit")
            self.process.close()
            self.process = None

    def _request(self, command, expected, timeout):
        self.pipe.send(command)
        if not self.pipe.poll(timeout):
            raise TimeoutError("No response from microphone")
        response = self.pipe.recv()
        if response[0] != expected:
            if response[0] == "error":
                logging.getLogger("companion").warning("独立收音失败：%s", response[1])
            raise OSError("Capture worker stopped")
        return response

    def __enter__(self):
        if self.process is None or not self.process.is_alive():
            self.shutdown()
            context = multiprocessing.get_context("spawn")
            parent, child = context.Pipe()
            try:
                process = context.Process(name="companion-mic", target=_capture,
                                          args=(child, self.device), daemon=True)
                process.start()
                self.pipe, self.process = parent, process
            except BaseException:
                parent.close()
                raise
            finally:
                child.close()
        try:
            _, self.input_latency = self._request("open", "opened", 6.)
            self.block_end = None
            self._queued = False
            self.longest_gap = 0.
            return self
        except BaseException:
            self.shutdown()
            raise

    @property
    def backlogged(self):
        if self.block_end is None:
            return False
        return self._queued or time.monotonic() - self.block_end > self.input_latency + .12

    def read(self):
        (_, pcm, gap, self.block_end, self._queued, self.loss,
         self.longest_gap) = self._request("read", "pcm", 2.)
        return pcm, gap

    def __exit__(self, *exc):
        try:
            self._request("close", "closed", 1.5)
        except Exception:
            self.shutdown()
