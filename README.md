<div align="center">

<img src="fileshare-logo.png" alt="FileShare logo" width="72">

# FileShare

**Send files between devices on the same network, AirDrop style. Private, peer to peer, no size limit.**

[![Website](https://img.shields.io/website?url=https%3A%2F%2Fwellorgs.github.io%2Ffileshare%2F&label=website)](https://wellorgs.github.io/fileshare/)
[![Version](https://img.shields.io/badge/version-1.60-blue)](https://wellorgs.github.io/fileshare/)
[![PRs Welcome](https://img.shields.io/badge/PRs-welcome-brightgreen)](https://github.com/wellorgs/fileshare/pulls)

![FileShare screenshot](screenshot.png)

</div>

**[Open FileShare](https://wellorgs.github.io/fileshare/)** (wellorgs.github.io/fileshare). No install, no sign up, works right now in your browser.

FileShare is a free, private way to send files straight from one device to another on the same Wi-Fi or LAN. Think of it as an AirDrop or Nearby Share that works between any two devices: Windows, Mac, Linux, iPhone, iPad, or Android. Open the page on two devices, connect with a 6 digit code or a QR scan, and drag a file over. It travels directly from one device to the other, end to end encrypted. Nothing is ever uploaded to a server.

There are two ways to use it, both free and both local only:

- **The web app** ([wellorgs.github.io/fileshare](https://wellorgs.github.io/fileshare/)): open it on both devices and pair with a code.
- **LAN Share** (`lanshare.py`): run it on a computer and every phone, tablet or computer on the same Wi-Fi just opens a page in its browser. Devices show up automatically, no codes, and it works with no internet at all. See [LAN Share](#lan-share-no-internet-no-codes).

Sending between devices on **different** networks (home to office, phone on mobile data) is planned as a paid FileShare Pro feature.

## Table of contents

- [Features](#features)
- [Quick start](#quick-start)
- [How it works](#how-it-works)
- [Privacy and security](#privacy-and-security)
- [Support this project](#support-this-project)
- [Contributors](#contributors)

## Features

- **Direct P2P transfer, end to end encrypted.** WebRTC data channels, encrypted by default. No file ever touches a server; the room code is only used to set up the connection.
- **Local network only (free).** Devices on the same Wi-Fi or LAN connect directly, with no relay server in the middle. Devices on different networks can't connect in the free version; that's FileShare Pro.
- **Room code and QR join.** No accounts, no pairing dance.
- **Multi device rooms.** A host sees every joined device. Click one to target it, or hit **All** to send to every connected device at once.
- **Folders.** Drag a folder in, or pick one from the file picker's dropdown. It arrives as a zip with the same folder layout. Very large folders (over 60,000 files or 3.5 GB) arrive as several numbered zips, so every unzip tool opens them.
- **Checksum verified transfers.** Every file is hashed on send and checked again on receipt, with a visible verified or mismatch badge, so silent corruption doesn't slip through.
- **Resumable transfers.** If a connection drops mid file, files under 64 MB pick up from the exact byte the receiver already has as soon as the device reconnects. Bigger files restart that one file.
- **Big files.** Files over 64 MB are read and sent in 4 MB blocks, each one checksummed, so the sending device never has to load the whole file into memory. Over 2 GB, Chrome and Edge on a computer write straight to disk.
- **Live speed and ETA** on every transfer in progress.
- **Re-send** a past file from History in one click, no digging through folders again.
- **Watch folder auto sync** (Chrome/Edge). Point it at a folder, like a camera roll or downloads dump, and new files sync automatically to your selected device.
- **Device avatars, names, and status** (Available, Busy, DND), synced live across connected devices.
- **Flash to identify.** Can't tell which physical device is "Swift Falcon"? One click makes its screen flash.
- **Light and dark theme**, no page reload.

## Quick start

1. Open **[wellorgs.github.io/fileshare](https://wellorgs.github.io/fileshare/)** on both devices. Nothing to install.
2. On device A, click **Create room**. You get a 6 digit code and a QR code.
3. On device B, either scan the QR or type the code under **Join a room**, then click **Connect**.
4. Drag files onto the drop zone (or click it to browse), pick who to send to, and hit **Send**.

Both devices need to be on the same Wi-Fi or network. Guest networks and some office networks keep devices from seeing each other ("client isolation"); FileShare can't connect on those. If the devices are on different networks, it tells you so instead of hanging.

## How it works

FileShare uses your browser's built in WebRTC to open a direct, encrypted connection between two devices. A small signaling step exchanges connection details so the two browsers can find each other, then it steps out of the way completely. From that point on, file data flows straight from one device to the other, never through a server.

In the free version the browser only offers its own local network addresses, so a connection can only form between devices that can reach each other directly. FileShare Pro (planned) adds a relay for devices on different networks; that relay only ever sees traffic that's already encrypted.

## LAN Share (no internet, no codes)

`lanshare.py` is a single Python file with no dependencies (Python 3.8 or newer). Run it on a computer:

```
python3 lanshare.py
python3 lanshare.py --dir ~/Downloads/LAN --name "Akhil's Mac"
```

It prints an address like `http://192.168.1.20:8000/`. Open it on your phone or any other device on the same Wi-Fi (the computer's own page at `http://localhost:8000/` shows a QR code for it). Then:

- Every open page appears in everyone's device list. Tap a device, then **Send files** or **Send a folder**, or drag files onto it on a computer.
- Files sent to the computer are saved in the `--dir` folder (default `./received`), keeping folder structure. Files sent to a phone download in its browser.
- Two computers on the same network that both run `lanshare.py` find each other automatically and can send to each other.
- Uploads go in 8 MB pieces. If the Wi-Fi drops or the phone locks for a moment, the transfer carries on from where it stopped (it keeps retrying for two minutes).
- Only devices on the local network can connect; anything else is refused.

On macOS the first run may ask whether Python can accept incoming connections; allow it so other devices can reach the page.

## Tests

```
python3 -m pytest tests/            # LAN Share: real server, real sockets
cd tests/browser && npm install && npm test   # both apps in real Chromium
```

## Privacy and security

- **No accounts, no analytics, no server side storage.** Nothing about you or your files is logged anywhere.
- **Files never pass through a server.** Only the room code does, to help two devices find each other.
- **Closing the tab ends the session.** Nothing persists anywhere but your own browser's local storage (your device name, avatar, and theme preference), and that never leaves your device.
- **This repository has no secrets, API keys, or credentials in it.** Everything it talks to uses public, keyless, or intentionally shared endpoints. Dependabot and secret scanning are enabled on this repo, and every change goes through a reviewed pull request, never a direct push to `master`.

Found a security issue? Please open an issue or reach out before disclosing it publicly.

## Support this project

FileShare is free, has no ads, and always will be. If it saved you a cloud upload or a cable and you'd like to say thanks, you can send a donation directly by UPI. No platform involved, no cut taken.

<img src="upi-qr.png" alt="UPI QR code" width="200">

**UPI ID:** `wello33000.ibz@icici`

## Contributors

Built and maintained by AD.

---

**Keywords:** file sharing, airdrop for windows, airdrop alternative, nearby share alternative, peer to peer file transfer, p2p file sharing, webrtc file transfer, send files between devices, cross platform file sharing, no upload file transfer, no cloud file sharing, private file transfer, secure file transfer, LAN file sharing, local network file sharing, large file transfer, send large files free, quick share alternative, share files between phone and pc, wireless file transfer, browser based file sharing, no size limit file transfer, direct device to device transfer, offline file transfer, cross network file transfer.
