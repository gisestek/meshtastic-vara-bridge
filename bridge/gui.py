from __future__ import annotations

import logging
import os
import queue
import sys
import threading
import traceback
import tkinter as tk
from tkinter import filedialog, messagebox, ttk

import yaml

from . import MESSAGE, __version__

_unhandled_logger = logging.getLogger("bridge.unhandled")


def _install_exception_hooks() -> None:
    """Route any uncaught exception (main thread or background thread)
    into the logging system instead of letting it vanish. In a
    --noconsole build there's no console to print a default traceback
    to, so without this an unhandled bug in a background thread (e.g.
    the VARA HF link thread) just silently stops working with zero
    trace of why.
    """

    def _log_thread_exception(args: threading.ExceptHookArgs) -> None:
        tb = "".join(
            traceback.format_exception(args.exc_type, args.exc_value, args.exc_traceback)
        )
        thread_name = args.thread.name if args.thread else "?"
        _unhandled_logger.error("Unhandled exception in thread %r:\n%s", thread_name, tb)

    def _log_main_exception(exc_type, exc_value, exc_tb) -> None:
        tb = "".join(traceback.format_exception(exc_type, exc_value, exc_tb))
        _unhandled_logger.error("Unhandled exception in main thread:\n%s", tb)

    threading.excepthook = _log_thread_exception
    sys.excepthook = _log_main_exception
from .config import (
    Config,
    DirectionConfig,
    FramingConfig,
    LoggingConfig,
    MeshtasticConfig,
    VaraConfig,
)
from .main import Bridge

DEFAULT_CONFIG_PATH = "config.yaml"


class _QueueLogHandler(logging.Handler):
    """Logging handler that pushes formatted records into a thread-safe
    queue, so the GUI's log pane can be updated from the Tk main thread.
    """

    def __init__(self, log_queue: "queue.Queue[str]"):
        super().__init__()
        self._queue = log_queue

    def emit(self, record: logging.LogRecord) -> None:
        self._queue.put(self.format(record))


def _csv_to_list(text: str) -> list[str]:
    return [item.strip() for item in text.split(",") if item.strip()]


def _list_to_csv(items: list[str]) -> str:
    return ", ".join(items)


class BridgeGui:
    def __init__(self, root: tk.Tk):
        _install_exception_hooks()
        self.root = root
        self.root.title(f"Meshtastic <-> VARA HF Bridge v{__version__}")
        self.root.geometry("760x640")
        self._set_window_icon()

        self._bridge: Bridge | None = None
        self._bridge_thread: threading.Thread | None = None
        self._log_queue: "queue.Queue[str]" = queue.Queue()
        self._config_path = DEFAULT_CONFIG_PATH
        # Updated live via StringVar traces, read by Bridge from
        # background threads (plain list reference swap, GIL-atomic) so
        # whitelist edits take effect without a reconnect.
        self._live_mesh_whitelist: list[str] = []
        self._live_vara_whitelist: list[str] = []

        self._build_widgets()
        self._load_into_form(self._default_config())
        if os.path.exists(self._config_path):
            self._load_config_file(self._config_path)

        self._ensure_logging(self.var_log_level.get())
        logging.getLogger(__name__).info("Meshtastic <-> VARA HF Bridge v%s starting up", __version__)

        self._poll_log_queue()
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)

    def _set_window_icon(self) -> None:
        # When frozen by PyInstaller, --icon embeds the .exe's own
        # file/taskbar icon; this additionally sets the window titlebar
        # icon, which Tk doesn't pick up from that automatically.
        project_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        base_dir = getattr(sys, "_MEIPASS", project_root)
        ico_path = os.path.join(base_dir, "icon.ico")
        if os.path.exists(ico_path):
            try:
                self.root.iconbitmap(default=ico_path)
            except tk.TclError:
                pass

    # -- config defaults / form <-> Config -----------------------------

    def _default_config(self) -> Config:
        return Config(
            meshtastic=MeshtasticConfig(),
            vara=VaraConfig(),
            framing=FramingConfig(),
            direction=DirectionConfig(),
            logging=LoggingConfig(level="DEBUG"),
        )

    def _build_widgets(self) -> None:
        notebook = ttk.Notebook(self.root)
        notebook.pack(fill="both", expand=True, padx=8, pady=8)

        mesh_tab = ttk.Frame(notebook)
        vara_tab = ttk.Frame(notebook)
        framing_tab = ttk.Frame(notebook)
        send_tab = ttk.Frame(notebook)
        notebook.add(mesh_tab, text="Meshtastic")
        notebook.add(vara_tab, text="VARA HF")
        notebook.add(framing_tab, text="Framing / Direction")
        notebook.add(send_tab, text="Send")

        # -- Meshtastic tab --
        self.var_serial_port = tk.StringVar()
        self.var_mesh_host = tk.StringVar()
        self.var_mesh_whitelist = tk.StringVar()

        self._labeled_entry(mesh_tab, 0, "Serial port (e.g. COM5)", self.var_serial_port)
        self._labeled_entry(mesh_tab, 1, "TCP host (instead of serial)", self.var_mesh_host)
        ttk.Label(mesh_tab, text="Whitelist (comma-separated node IDs/names)").grid(
            row=2, column=0, sticky="w", padx=8, pady=4
        )
        ttk.Entry(mesh_tab, textvariable=self.var_mesh_whitelist, width=40).grid(
            row=2, column=1, sticky="ew", padx=8, pady=4
        )
        ttk.Button(mesh_tab, text="Apply", command=self._on_apply_mesh_whitelist).grid(
            row=2, column=2, padx=8, pady=4
        )

        # -- VARA HF tab --
        self.var_vara_host = tk.StringVar(value="127.0.0.1")
        self.var_cmd_port = tk.StringVar(value="8300")
        self.var_data_port = tk.StringVar(value="8301")
        self.var_mycall = tk.StringVar()
        self.var_remote_call = tk.StringVar()
        self.var_vara_whitelist = tk.StringVar()
        self.var_reconnect_delay = tk.StringVar(value="30")

        self._labeled_entry(vara_tab, 0, "VARA host", self.var_vara_host)
        self._labeled_entry(vara_tab, 1, "Command port", self.var_cmd_port)
        self._labeled_entry(vara_tab, 2, "Data port", self.var_data_port)
        self._labeled_entry(vara_tab, 3, "My callsign", self.var_mycall)
        self._labeled_entry(vara_tab, 4, "Remote callsign", self.var_remote_call)
        ttk.Label(vara_tab, text="Whitelist (comma-separated tags/callsigns)").grid(
            row=5, column=0, sticky="w", padx=8, pady=4
        )
        ttk.Entry(vara_tab, textvariable=self.var_vara_whitelist, width=40).grid(
            row=5, column=1, sticky="ew", padx=8, pady=4
        )
        ttk.Button(vara_tab, text="Apply", command=self._on_apply_vara_whitelist).grid(
            row=5, column=2, padx=8, pady=4
        )
        self._labeled_entry(vara_tab, 6, "Reconnect delay (seconds)", self.var_reconnect_delay)

        # -- Framing / Direction tab --
        self.var_mesh_to_hf_tag = tk.StringVar()
        self.var_hf_to_mesh_tag = tk.StringVar()
        self.var_mesh_to_hf_keyword = tk.StringVar()
        self.var_hf_to_mesh_keyword = tk.StringVar()
        self.var_mesh_to_hf_enabled = tk.BooleanVar(value=True)
        self.var_hf_to_mesh_enabled = tk.BooleanVar(value=True)

        self._labeled_entry(framing_tab, 0, "Mesh -> HF tag", self.var_mesh_to_hf_tag)
        self._labeled_entry(framing_tab, 1, "HF -> Mesh tag", self.var_hf_to_mesh_tag)
        self._labeled_entry(
            framing_tab,
            2,
            "Mesh -> HF required keyword (optional)",
            self.var_mesh_to_hf_keyword,
        )
        self._labeled_entry(
            framing_tab,
            3,
            "HF -> Mesh required keyword (optional)",
            self.var_hf_to_mesh_keyword,
        )
        ttk.Checkbutton(
            framing_tab, text="Forward Mesh -> HF", variable=self.var_mesh_to_hf_enabled
        ).grid(row=4, column=0, columnspan=2, sticky="w", padx=8, pady=4)
        ttk.Checkbutton(
            framing_tab, text="Forward HF -> Mesh", variable=self.var_hf_to_mesh_enabled
        ).grid(row=5, column=0, columnspan=2, sticky="w", padx=8, pady=4)
        ttk.Button(framing_tab, text="Apply", command=self._on_apply_framing_direction).grid(
            row=6, column=0, columnspan=2, sticky="w", padx=8, pady=8
        )

        # -- Send tab: operator-authored messages, bypass whitelist/keyword gate --
        mesh_send_box = ttk.LabelFrame(send_tab, text="Send to Meshtastic")
        mesh_send_box.pack(fill="x", padx=8, pady=8)
        self.var_mesh_send_text = tk.StringVar()
        mesh_send_entry = ttk.Entry(mesh_send_box, textvariable=self.var_mesh_send_text)
        mesh_send_entry.pack(side="left", fill="x", expand=True, padx=8, pady=8)
        mesh_send_entry.bind("<Return>", lambda _evt: self._on_send_to_mesh())
        ttk.Button(mesh_send_box, text="Send", command=self._on_send_to_mesh).pack(
            side="left", padx=8, pady=8
        )

        vara_send_box = ttk.LabelFrame(send_tab, text="Send to VARA HF")
        vara_send_box.pack(fill="x", padx=8, pady=8)
        self.var_vara_send_text = tk.StringVar()
        vara_send_entry = ttk.Entry(vara_send_box, textvariable=self.var_vara_send_text)
        vara_send_entry.pack(side="left", fill="x", expand=True, padx=8, pady=8)
        vara_send_entry.bind("<Return>", lambda _evt: self._on_send_to_vara())
        ttk.Button(vara_send_box, text="Send", command=self._on_send_to_vara).pack(
            side="left", padx=8, pady=8
        )

        # -- controls --
        controls = ttk.Frame(self.root)
        controls.pack(fill="x", padx=8, pady=(0, 4))

        ttk.Button(controls, text="Load config...", command=self._on_load_config).pack(
            side="left"
        )
        ttk.Button(controls, text="Save config...", command=self._on_save_config).pack(
            side="left", padx=4
        )

        self.var_log_level = tk.StringVar(value="DEBUG")
        ttk.Label(controls, text="Log level:").pack(side="left", padx=(16, 4))
        log_level_box = ttk.Combobox(
            controls,
            textvariable=self.var_log_level,
            values=["MESSAGES", "DEBUG", "INFO", "WARNING", "ERROR"],
            width=10,
            state="readonly",
        )
        log_level_box.pack(side="left")
        log_level_box.bind("<<ComboboxSelected>>", lambda _evt: self._apply_log_level())

        # -- per-network connect/disconnect controls --
        net_controls = ttk.Frame(self.root)
        net_controls.pack(fill="x", padx=8, pady=(0, 4))

        mesh_box = ttk.LabelFrame(net_controls, text="Meshtastic")
        mesh_box.pack(side="left", fill="x", expand=True, padx=(0, 4))
        self.mesh_connect_button = ttk.Button(
            mesh_box, text="Connect", command=self._on_connect_mesh
        )
        self.mesh_connect_button.pack(side="left", padx=4, pady=4)
        self.mesh_disconnect_button = ttk.Button(
            mesh_box, text="Disconnect", command=self._on_disconnect_mesh, state="disabled"
        )
        self.mesh_disconnect_button.pack(side="left", padx=4, pady=4)
        self.mesh_status_var = tk.StringVar(value="Disconnected")
        ttk.Label(mesh_box, textvariable=self.mesh_status_var).pack(side="left", padx=8)

        vara_box = ttk.LabelFrame(net_controls, text="VARA HF")
        vara_box.pack(side="left", fill="x", expand=True, padx=(4, 0))
        self.vara_listen_button = ttk.Button(
            vara_box, text="Listen", command=self._on_listen_vara
        )
        self.vara_listen_button.pack(side="left", padx=4, pady=4)
        self.vara_connect_button = ttk.Button(
            vara_box, text="Connect", command=self._on_connect_vara
        )
        self.vara_connect_button.pack(side="left", padx=4, pady=4)
        self.vara_disconnect_button = ttk.Button(
            vara_box, text="Disconnect", command=self._on_disconnect_vara, state="disabled"
        )
        self.vara_disconnect_button.pack(side="left", padx=4, pady=4)
        self.vara_status_var = tk.StringVar(value="Disconnected")
        ttk.Label(vara_box, textvariable=self.vara_status_var).pack(side="left", padx=8)

        # -- log pane --
        log_frame = ttk.LabelFrame(self.root, text="Log")
        log_frame.pack(fill="both", expand=True, padx=8, pady=(0, 8))
        self.log_text = tk.Text(log_frame, height=14, state="disabled", wrap="word")
        self.log_text.pack(fill="both", expand=True)
        self.log_text.tag_config("rejected", foreground="#c0392b")
        self.log_text.tag_config("passed", foreground="#27ae60")

    def _on_apply_mesh_whitelist(self) -> None:
        self._live_mesh_whitelist = _csv_to_list(self.var_mesh_whitelist.get())
        logging.getLogger("bridge.gui").log(
            MESSAGE, "Mesh whitelist applied: %s", self._live_mesh_whitelist or "(allow all)"
        )

    def _on_apply_vara_whitelist(self) -> None:
        self._live_vara_whitelist = _csv_to_list(self.var_vara_whitelist.get())
        logging.getLogger("bridge.gui").log(
            MESSAGE, "VARA whitelist applied: %s", self._live_vara_whitelist or "(allow all)"
        )

    def _on_apply_framing_direction(self) -> None:
        if self._bridge is None:
            messagebox.showinfo(
                "Apply",
                "No active bridge yet — these settings will be used the next time "
                "you Connect/Listen.",
            )
            return
        self._bridge.update_framing(
            mesh_to_hf_tag=self.var_mesh_to_hf_tag.get().strip(),
            hf_to_mesh_tag=self.var_hf_to_mesh_tag.get().strip(),
            mesh_to_hf_keyword=self.var_mesh_to_hf_keyword.get().strip(),
            hf_to_mesh_keyword=self.var_hf_to_mesh_keyword.get().strip(),
        )
        self._bridge.update_direction(
            mesh_to_hf=self.var_mesh_to_hf_enabled.get(),
            hf_to_mesh=self.var_hf_to_mesh_enabled.get(),
        )

    def _labeled_entry(self, parent, row: int, label: str, var: tk.StringVar) -> None:
        ttk.Label(parent, text=label).grid(row=row, column=0, sticky="w", padx=8, pady=4)
        ttk.Entry(parent, textvariable=var, width=40).grid(
            row=row, column=1, sticky="ew", padx=8, pady=4
        )
        parent.columnconfigure(1, weight=1)

    def _load_into_form(self, cfg: Config) -> None:
        self.var_serial_port.set(cfg.meshtastic.serial_port or "")
        self.var_mesh_host.set(cfg.meshtastic.host or "")
        self.var_mesh_whitelist.set(_list_to_csv(cfg.meshtastic.whitelist))

        self.var_vara_host.set(cfg.vara.host)
        self.var_cmd_port.set(str(cfg.vara.cmd_port))
        self.var_data_port.set(str(cfg.vara.data_port))
        self.var_mycall.set(cfg.vara.mycall)
        self.var_remote_call.set(cfg.vara.remote_call)
        self.var_vara_whitelist.set(_list_to_csv(cfg.vara.whitelist))
        self.var_reconnect_delay.set(str(cfg.vara.reconnect_delay_seconds))

        self.var_mesh_to_hf_tag.set(cfg.framing.mesh_to_hf_tag)
        self.var_hf_to_mesh_tag.set(cfg.framing.hf_to_mesh_tag)
        self.var_mesh_to_hf_keyword.set(cfg.framing.mesh_to_hf_keyword)
        self.var_hf_to_mesh_keyword.set(cfg.framing.hf_to_mesh_keyword)
        self.var_mesh_to_hf_enabled.set(cfg.direction.mesh_to_hf)
        self.var_hf_to_mesh_enabled.set(cfg.direction.hf_to_mesh)
        self.var_log_level.set(cfg.logging.level)

    def _form_to_config(self) -> Config:
        mycall = self.var_mycall.get().strip()
        remote_call = self.var_remote_call.get().strip()
        if not mycall or not remote_call:
            raise ValueError("My callsign and Remote callsign are required")

        return Config(
            meshtastic=MeshtasticConfig(
                serial_port=self.var_serial_port.get().strip() or None,
                host=self.var_mesh_host.get().strip() or None,
                whitelist=_csv_to_list(self.var_mesh_whitelist.get()),
            ),
            vara=VaraConfig(
                host=self.var_vara_host.get().strip(),
                cmd_port=int(self.var_cmd_port.get()),
                data_port=int(self.var_data_port.get()),
                mycall=mycall,
                remote_call=remote_call,
                whitelist=_csv_to_list(self.var_vara_whitelist.get()),
                reconnect_delay_seconds=int(self.var_reconnect_delay.get()),
            ),
            framing=FramingConfig(
                mesh_to_hf_tag=self.var_mesh_to_hf_tag.get().strip(),
                hf_to_mesh_tag=self.var_hf_to_mesh_tag.get().strip(),
                mesh_to_hf_keyword=self.var_mesh_to_hf_keyword.get().strip(),
                hf_to_mesh_keyword=self.var_hf_to_mesh_keyword.get().strip(),
            ),
            direction=DirectionConfig(
                mesh_to_hf=self.var_mesh_to_hf_enabled.get(),
                hf_to_mesh=self.var_hf_to_mesh_enabled.get(),
            ),
            logging=LoggingConfig(level=self.var_log_level.get()),
        )

    # -- config file I/O ------------------------------------------------

    def _load_config_file(self, path: str) -> None:
        try:
            cfg = Config.load(path)
        except Exception as exc:
            messagebox.showerror("Load config", f"Failed to load {path}:\n{exc}")
            return
        self._load_into_form(cfg)
        self._config_path = path

    def _on_load_config(self) -> None:
        path = filedialog.askopenfilename(filetypes=[("YAML", "*.yaml;*.yml")])
        if path:
            self._load_config_file(path)

    def _on_save_config(self) -> None:
        try:
            cfg = self._form_to_config()
        except ValueError as exc:
            messagebox.showerror("Save config", str(exc))
            return
        path = filedialog.asksaveasfilename(
            defaultextension=".yaml",
            initialfile=self._config_path,
            filetypes=[("YAML", "*.yaml;*.yml")],
        )
        if not path:
            return
        data = {
            "meshtastic": vars(cfg.meshtastic),
            "vara": vars(cfg.vara),
            "framing": vars(cfg.framing),
            "direction": vars(cfg.direction),
            "logging": vars(cfg.logging),
        }
        with open(path, "w", encoding="utf-8") as f:
            yaml.safe_dump(data, f, sort_keys=False)
        self._config_path = path
        messagebox.showinfo("Save config", f"Saved to {path}")

    # -- connect/disconnect ----------------------------------------------

    def _ensure_logging(self, level: str) -> None:
        if not getattr(self, "_logging_set_up", False):
            handler = _QueueLogHandler(self._log_queue)
            handler.setFormatter(
                logging.Formatter("%(asctime)s %(levelname)s [%(name)s] %(message)s")
            )
            logging.getLogger().addHandler(handler)
            self._log_handler = handler
            self._logging_set_up = True
        self._apply_log_level(level)

    def _apply_log_level(self, level: str | None = None) -> None:
        level = level if level is not None else self.var_log_level.get()
        if level.upper() == "MESSAGES":
            # MESSAGE (25) sits between INFO and WARNING: this hides
            # routine DEBUG/INFO protocol noise while still showing
            # PASSED/REJECTED/setting-applied lines plus any WARNING/
            # ERROR (including unhandled-exception reports).
            logging.getLogger().setLevel(MESSAGE)
        else:
            logging.getLogger().setLevel(getattr(logging, level.upper(), logging.DEBUG))

    def _ensure_bridge(self) -> Bridge:
        if self._bridge is None:
            cfg = self._form_to_config()
            self._ensure_logging(cfg.logging.level)
            self._bridge = Bridge(
                cfg,
                on_vara_status=self._on_vara_status,
                mesh_whitelist_provider=lambda: self._live_mesh_whitelist,
                vara_whitelist_provider=lambda: self._live_vara_whitelist,
            )
        return self._bridge

    _VARA_STATUS_LABELS = {
        "listening": "Listening...",
        "connecting": "Connecting...",
        "connected": "Connected",
        "disconnected": "Disconnected, listening...",
        "failed": "Connect failed, retrying...",
    }

    def _on_vara_status(self, state: str) -> None:
        # Called from the VaraLink background thread; only touch Tk state
        # via root.after so it happens on the main thread.
        label = self._VARA_STATUS_LABELS.get(state, state)
        self.root.after(0, lambda: self.vara_status_var.set(label))

    def _on_connect_mesh(self) -> None:
        try:
            bridge = self._ensure_bridge()
        except ValueError as exc:
            messagebox.showerror("Connect Meshtastic", str(exc))
            return

        def _run():
            try:
                bridge.connect_mesh()
                self.root.after(0, lambda: self.mesh_status_var.set("Connected"))
            except Exception as exc:  # noqa: BLE001
                self._log_queue.put(f"FATAL: failed to connect Meshtastic: {exc}")
                self.root.after(0, self._on_mesh_connect_failed)

        threading.Thread(target=_run, daemon=True).start()
        self.mesh_status_var.set("Connecting...")
        self.mesh_connect_button.config(state="disabled")
        self.mesh_disconnect_button.config(state="normal")

    def _on_mesh_connect_failed(self) -> None:
        self.mesh_status_var.set("Disconnected (error)")
        self.mesh_connect_button.config(state="normal")
        self.mesh_disconnect_button.config(state="disabled")

    def _on_disconnect_mesh(self) -> None:
        if self._bridge is not None:
            self._bridge.disconnect_mesh()
        self.mesh_status_var.set("Disconnected")
        self.mesh_connect_button.config(state="normal")
        self.mesh_disconnect_button.config(state="disabled")
        self._maybe_release_bridge()

    def _on_send_to_mesh(self) -> None:
        text = self.var_mesh_send_text.get().strip()
        if not text:
            return
        if self._bridge is None:
            messagebox.showerror("Send to Meshtastic", "Connect Meshtastic (or VARA HF) first.")
            return
        try:
            self._bridge.send_to_mesh(text)
        except RuntimeError as exc:
            messagebox.showerror("Send to Meshtastic", str(exc))
            return
        self.var_mesh_send_text.set("")

    def _on_send_to_vara(self) -> None:
        text = self.var_vara_send_text.get().strip()
        if not text:
            return
        if self._bridge is None:
            messagebox.showerror("Send to VARA HF", "Connect VARA HF (or Meshtastic) first.")
            return
        self._bridge.send_to_vara(text)
        self.var_vara_send_text.set("")

    def _start_vara(self, initiate_connect: bool) -> None:
        try:
            bridge = self._ensure_bridge()
        except ValueError as exc:
            messagebox.showerror("VARA HF", str(exc))
            return

        def _run():
            try:
                bridge.connect_vara(initiate_connect=initiate_connect)
            except Exception as exc:  # noqa: BLE001
                self._log_queue.put(f"FATAL: failed to start VARA HF: {exc}")
                self.root.after(0, self._on_vara_connect_failed)

        threading.Thread(target=_run, daemon=True).start()
        self.vara_status_var.set("Connecting..." if initiate_connect else "Listening...")
        self.vara_listen_button.config(state="disabled")
        self.vara_connect_button.config(state="disabled")
        self.vara_disconnect_button.config(state="normal")

    def _on_listen_vara(self) -> None:
        self._start_vara(initiate_connect=False)

    def _on_connect_vara(self) -> None:
        self._start_vara(initiate_connect=True)

    def _on_vara_connect_failed(self) -> None:
        self.vara_status_var.set("Disconnected (error)")
        self.vara_listen_button.config(state="normal")
        self.vara_connect_button.config(state="normal")
        self.vara_disconnect_button.config(state="disabled")

    def _on_disconnect_vara(self) -> None:
        if self._bridge is not None:
            self._bridge.disconnect_vara()
        self.vara_status_var.set("Disconnected")
        self.vara_listen_button.config(state="normal")
        self.vara_connect_button.config(state="normal")
        self.vara_disconnect_button.config(state="disabled")
        self._maybe_release_bridge()

    def _maybe_release_bridge(self) -> None:
        mesh_idle = self.mesh_disconnect_button.cget("state") == "disabled"
        vara_idle = self.vara_disconnect_button.cget("state") == "disabled"
        if mesh_idle and vara_idle:
            self._bridge = None

    def _on_close(self) -> None:
        if self._bridge is not None:
            self._bridge.stop()
            self._bridge = None
        self.root.destroy()

    # -- log pane polling --------------------------------------------------

    def _poll_log_queue(self) -> None:
        while True:
            try:
                line = self._log_queue.get_nowait()
            except queue.Empty:
                break
            tag = None
            if "REJECTED" in line:
                tag = "rejected"
            elif "PASSED" in line:
                tag = "passed"
            self.log_text.config(state="normal")
            if tag:
                self.log_text.insert("end", line + "\n", tag)
            else:
                self.log_text.insert("end", line + "\n")
            self.log_text.see("end")
            self.log_text.config(state="disabled")
        self.root.after(200, self._poll_log_queue)


def main() -> None:
    root = tk.Tk()
    BridgeGui(root)
    root.mainloop()


if __name__ == "__main__":
    main()
