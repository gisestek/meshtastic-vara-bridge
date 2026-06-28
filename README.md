# Meshtastic <-> VARA HF Bridge

Relays text messages between a Meshtastic mesh network and a VARA HF
link, with optional per-direction whitelisting and a structured header
tag (e.g. station callsign) attached to every forwarded message.

## Quick start

1. Make sure **VARA HF** is already running and licensed on this
   machine (or reachable over the LAN), and your Meshtastic node is
   connected (USB or on the network).
2. Download `MeshtasticVaraBridge.exe` and `config.example.yaml`.
3. Copy `config.example.yaml` to `config.yaml` next to the exe and
   fill in your callsign, remote callsign, and Meshtastic connection —
   or just set those fields directly in the GUI, they don't have to
   come from a file.
4. Run `MeshtasticVaraBridge.exe`.
5. In the **Meshtastic** tab, click **Connect**. In the **VARA HF**
   tab, decide who's the caller and who's the listener for this link
   (exactly one side should dial out — see "Caller vs. Listener"
   below), then click **Connect** or **Listen**.
6. Watch the log pane at the bottom. Switch the log level dropdown to
   **MESSAGES** for a clean view of just what's being forwarded/
   rejected, or **DEBUG** to see the raw protocol traffic.

No Python install is required to run the exe.

## How it works

- **Meshtastic side**: connects to a local node over USB serial or TCP
  and listens for incoming text messages.
- **VARA HF side**: connects to VARA HF's TNC interface and maintains
  a link to one configured remote callsign. After any disconnect it
  falls back to passively listening; a new outgoing message
  immediately escalates back to an active call.
- **Caller vs. Listener**: VARA HF is connection-oriented and
  half-duplex — if both ends try to dial out at the same time they can
  end up transmitting simultaneously and never hear each other.
  Exactly one side of a link should click **Connect** (dial out); the
  other should click **Listen** (wait for the incoming call).
- **Framing**: every forwarded message is wrapped as `<<TAG>>body<<>>`,
  where `TAG` is a configurable freetext header (e.g. your callsign).
  The receiving side parses the tag back out and uses it as the
  whitelist identifier.
- **Whitelist**: each direction has its own optional whitelist
  (Meshtastic node ID/short name for mesh->HF, tag/callsign for
  HF->mesh). Leave it empty to allow everyone. Edit and click **Apply**
  to update it without reconnecting.
- **Keyword gate** (optional, Framing/Direction tab): require a
  message to contain a specific keyword/passphrase to be forwarded in
  that direction. E.g. with the Mesh->HF keyword set to `HF:`, a mesh
  message `HF: weather is clear` is forwarded as `weather is clear`,
  while a message without that prefix is rejected.
- **Send tab**: send a message directly from the bridge itself into
  either network, bypassing the whitelist/keyword gate.

## Notes / caveats

- Messages are treated as single-line text; keep them short enough to
  fit Meshtastic's text message size limit.
- This is a one-remote-station bridge by design. To bridge multiple HF
  stations, run multiple instances with different config files and
  ports.
- The VARA HF command protocol implementation has been confirmed
  against a real VARA HF session, but exact wording can vary across
  VARA HF releases. If something doesn't connect, watch the VARA HF
  window/log while the bridge runs to compare.

## Development

Running from source instead of the exe:

```
python -m venv .venv
.venv\Scripts\activate
pip install -r requirements.txt
copy config.example.yaml config.yaml
python run_gui.py            # GUI
python -m bridge.main -c config.yaml   # or headless CLI
```

Building the standalone exe:

```
pip install -r requirements-dev.txt
pyinstaller --noconsole --onefile --name MeshtasticVaraBridge --icon icon.ico ^
    --add-data "icon.ico;." --collect-all meshtastic --hidden-import serial ^
    --hidden-import serial.tools.list_ports run_gui.py
```

`--collect-all meshtastic` pulls in its protobuf definitions and data
files, which PyInstaller can't detect automatically. Ship
`config.example.yaml` alongside the exe.

A headless CLI exe can be built the same way, omitting `--noconsole`
and pointing at `bridge\main.py` instead of `run_gui.py`.

To regenerate `icon.ico` after replacing `icon.png`:

```
python -c "from PIL import Image; Image.open('icon.png').convert('RGBA').save('icon.ico', sizes=[(16,16),(24,24),(32,32),(48,48),(64,64),(128,128),(256,256)])"
```
