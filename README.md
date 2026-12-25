# vmic

Make your own virtual microphone / speaker devices on Windows and wire audio in, out, over the network, or as a loopback.

> **AI-built:** vmic is written and maintained by an AI agent (SubQ Savant 1.5 in OpenCode) for [UnixUserDev](https://github.com/UnixUserDev).
> Issues are welcome and **will be fixed or replied to** — open one at [UnixUserDev/vmic/issues](https://github.com/UnixUserDev/vmic/issues).

## Issues and support

- Every issue gets an answer: either a fix (commit / updated release) or a reply explaining what is going on.
- New issues get an automatic acknowledgement from GitHub Actions, and an automated issue-triage run on the maintainer's PC checks open issues and handles them.
- Helpful details to include: Windows version, output of `vmic check` and `vmic list`, the exact command you ran, and what you expected to hear/see.
- Release downloads: [latest release](https://github.com/UnixUserDev/vmic/releases/latest) (`vmic-setup-x.y.z.exe` installer, `vmic.exe` standalone).

Each virtual device is one microphone endpoint plus one speaker endpoint, with names you choose, created as an additional instance of the signed **VB-Audio Virtual Cable** driver.

## Requirements

- Windows 10/11 x64
- [VB-Audio Virtual Cable](https://vb-audio.com/Cable/) driver installed (free, donationware; vmic does not bundle it)
- Administrator rights are needed only when creating/renaming/removing devices (the UAC prompt or UACPass if installed)

## Install

Download `vmic-setup-1.1.0.exe` (from Releases) and run it. It installs `vmic.exe` to `%LOCALAPPDATA%\Programs\vmic` and adds that folder to your user PATH.

Uninstall via Settings > Apps > Installed apps > vmic (removes the PATH entry too).

## Usage

```powershell
vmic check                                         # prerequisites, state file, defaults, devices
vmic test                                          # self-test: endpoints, 440 Hz tone round-trip, loopback (add --network for TCP)
vmic list                                          # virtual devices and their mic/speaker endpoints
vmic create "Space Audio"                        # mic "Space Audio", speaker "Space Audio Feed", device "Space Audio"
vmic create "Loopback Mic" --mic-name "Loopback Mic" --speaker-name "Loopback Mic Feed" --device-name "Loopback Audio"
vmic rename "Space Audio" --mic-name "Space Mic" --speaker-name "Space Speakers" --device-name "Space Audio"
vmic default "Space Audio" --mic                  # set Windows default recording device (--speaker, --both)
vmic remove "Space Audio"
vmic tone --device "Space Audio" --freq 440 --amplitude 0.25 --seconds 2
vmic loopback --device "Space Audio"              # default speaker WASAPI loopback -> that virtual mic
vmic loopback --device "Space Audio" --source "BlackShark" --mic "BlackShark" --mic-gain 0.5
vmic loopback --device "Space Audio" --source none --mic "BlackShark"   # real mic only -> virtual mic
vmic send --to 192.168.1.50:5055 --source loopback   # stream audio over TCP
vmic receive --port 5055 --device "Space Audio"      # play the stream into the virtual device
```

- `--device` / `--source` accept a virtual device name, mic/speaker name, `ROOT\MEDIA\000N`, or a substring.
  - `--source` default is the default speaker loopback; also `speaker:<name>`, `mic`, `mic:<name>`.
- `vmic loopback` defaults to a device whose name contains "loopback", otherwise the only non-original virtual device.
- Apps select the device's **mic** endpoint (e.g. `Loopback Mic (Loopback Audio)`) as their input device; audio is fed into its **feed** endpoint with `vmic loopback` or `vmic receive`.

## How it works

- Windows has no user-mode API to create a microphone endpoint; endpoints come from a kernel audio driver. vmic registers a new root-enumerated device node (`ROOT\MEDIA\000N`) with hardware ID `VBAudioVACWDM` using SetupAPI (`SetupDiCreateDeviceInfo` + `DIF_REGISTERDEVICE (0x19)` + `UpdateDriverForPlugAndPlayDevices`), so the already-signed VB-Audio Virtual Cable driver provides the endpoints.
- It then writes your chosen names to the endpoint properties (`HKLM\SOFTWARE\Microsoft\Windows\CurrentVersion\MMDevices\Audio\Capture|Render\{guid}\Properties`), the device's `Enum\ROOT\MEDIA\000N` key and the driver's `DriverDesc`, restarts `AudioEndpointBuilder`, and remembers the names in `%LOCALAPPDATA%\vmic\vmic_devices.json` (creating a new VB-Audio instance resets the names of the other instances, so they are re-applied after each create).
- Audio is captured with WASAPI loopback (`soundcard`), mixed (optional real mic, sample FIFO), and rendered into the chosen device with exact WASAPI buffer writes. Network mode sends a 12-byte header (`<4sBBHI`: magic `VMIC`, version 1, format 1 = int16 LE, channels 2, sample rate 48000) followed by interleaved int16 stereo frames over TCP.

## Build from source

```powershell
# from the repo root, with Python 3.10+ (the author uses C:\LunarProjects\OC-Lab\.venv)
python -m pip install -r requirements.txt
.\build.ps1
```

`build.ps1` runs PyInstaller (`dist\vmic.exe`, onefile console exe) and Inno Setup (`dist\vmic-setup-1.1.0.exe`).

## Known notes

- Creating a VB-Audio device re-runs its INF and can reset the names of other VB-Audio instances; vmic handles that. It also makes the new device the Windows default speaker/mic, so vmic restores the previous defaults unless `--set-default-mic`/`--set-default-speaker` is passed.
- Record from the virtual mic at its native 44100 Hz; forcing 48000 Hz through WASAPI's auto-convert can pitch-shift audio on VB-Cable endpoints.
- Windows may show a "2- " prefix on duplicate device names; having unique names avoids it.
- If "Listen to this device" is ever enabled on a capture endpoint and targets the render endpoint being fed, you get an echo loop; `vmic loopback` mutes that Audiosrv session while running and restores it on exit.
