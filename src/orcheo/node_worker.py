"""One-shot WASI runner. Its parent supplies validated code over stdin."""

import os
import resource
import sys
import threading
import time


def run_module(engine, linker, store, path):
    from wasmtime import Func, Module

    # Compilation is bounded by the worker's CPU and parent wall limits.
    # Start the guest epoch only once compilation has finished: under CPU
    # contention compilation alone can exceed the guest's time budget.
    module = Module.from_file(engine, path)
    store.set_epoch_deadline(1)
    timer = threading.Timer(1.5, engine.increment_epoch)
    timer.daemon = True
    timer.start()
    try:
        instance = linker.instantiate(store, module)
        start = instance.exports(store).get("_start")
        if not isinstance(start, Func):
            os._exit(74)
        start(store)
    finally:
        timer.cancel()
        timer.join()


def main():
    if sys.argv[1:] not in ([], ["--large-input"]):
        os._exit(74)
    large_input = bool(sys.argv[1:])
    # Apply limits before loading the WASM engine. No guest directories,
    # environment variables, host functions or inherited file descriptors.
    resource.setrlimit(resource.RLIMIT_CPU, (3, 3))
    # macOS does not support lowering RLIMIT_AS. Guest linear memory is
    # bounded by the store on every platform.
    if sys.platform != "darwin":
        resource.setrlimit(resource.RLIMIT_AS, (1024**3, 1024**3))
    def watch_memory():
        while True:
            maximum = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
            if maximum * (1 if sys.platform == "darwin" else 1024) > 512 * 1024**2:
                os._exit(73)
            time.sleep(0.025)

    threading.Thread(target=watch_memory, daemon=True).start()
    code = sys.stdin.buffer.read(4 * 1024 * 1024 + 1)
    if len(code) > 4 * 1024 * 1024:
        os._exit(73)
    try:
        from wasmtime import Config, Engine, ExitTrap, Func, FuncType, Linker, Store, Trap, TrapCode, ValType, WasiConfig
        from .nodes import MAX_OUTPUT, provenance
        import micropython_wasm

        provenance()
        config = Config()
        config.consume_fuel = True
        config.epoch_interruption = True
        config.wasm_exceptions = True
        config.max_wasm_stack = 512 * 1024
        config.memory_reservation = 16 * 1024 * 1024
        config.memory_guard_size = 0
        config.memory_reservation_for_growth = 0
        engine = Engine(config)
        store = Store(engine)
        store.set_limits(memory_size=16 * 1024 * 1024, instances=1, memories=1,
                         tables=8, table_elements=10_000)
        store.set_fuel(80_000_000 if large_input else 20_000_000)
        stdout, stderr = bytearray(), bytearray()

        def capture(target, data):
            if len(stdout) + len(stderr) + len(data) > MAX_OUTPUT:
                # Stop the instance at the write boundary, before buffering.
                os._exit(75)
            target.extend(data)

        wasi = WasiConfig()
        wasi.argv = ["micropython", "-c", code.decode("utf-8")]
        wasi.env = []
        wasi.stdout_custom = lambda data: capture(stdout, data)
        wasi.stderr_custom = lambda data: capture(stderr, data)
        store.set_wasi(wasi)
        linker = Linker(engine)
        linker.define_wasi()
        def denied_host_call(*_):
            raise Trap("Host calls are disabled")

        linker.define(store, "micropython_wasm", "host_call",
                      Func(store, FuncType([ValType.i32()] * 6, [ValType.i32()]), denied_host_call))
        linker.define(store, "micropython_wasm", "host_result_cap",
                      Func(store, FuncType([], [ValType.i32()]), lambda: 0))
        try:
            run_module(engine, linker, store, str(micropython_wasm.default_wasm_path()))
        except Trap as exc:
            if exc.trap_code in (TrapCode.OUT_OF_FUEL, TrapCode.INTERRUPT):
                os._exit(73)
            os._exit(74)
        except ExitTrap as exc:
            if exc.code:
                os._exit(74)
        if stderr:
            os._exit(74)
        sys.stdout.buffer.write(stdout)
        sys.stdout.buffer.flush()
        # Wasmtime's WASI output callbacks can run on Tokio threads. Exit
        # while the engine and Python interpreter are still alive, avoiding
        # callback races during interpreter shutdown in this one-shot process.
        os._exit(0)
    except Exception:
        # Never pass guest output, source or host exception text to the caller.
        os._exit(74)


if __name__ == "__main__":
    sys.exit(main())
