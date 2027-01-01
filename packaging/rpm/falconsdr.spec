Name:           falconsdr
Version:        1.12.1
Release:        1%{?dist}
Summary:        Wideband SDR radio scanner (self-contained build)
License:        GPL-3.0-or-later
URL:            https://github.com/rafafunt/FalconSDR
Source0:        https://github.com/rafafunt/FalconSDR/archive/refs/tags/v%{version}.tar.gz
BuildArch:      x86_64
# PyInstaller bundle needs these at build time only.
BuildRequires:  python3 >= 3.10
BuildRequires:  python3-pip
BuildRequires:  binutils
BuildRequires:  cargo
BuildRequires:  gcc
BuildRequires:  systemd-rpm-macros
# Runtime: self-contained /opt bundle (RTL-SDR; HackRF/Airspy natively). ffmpeg is optional
# (MP3 output falls back to the bundled imageio-ffmpeg binary, system one wins).
Recommends:     ffmpeg
# /opt/falconsdr ships its own bundled .so files (Python, numpy, ...):
# rpm's automatic dependency scan would pick those up as system
# requirements (e.g. libuuid-...so.1.3.0(UUID_1.0)) that no distro
# provides, making the package uninstallable. The bundle needs nothing
# from the system beyond glibc + udev, so both directions are off.
AutoReqProv:    no
# File-based requirement: Fedora ships udevadm in systemd-udev, openSUSE
# in udev - a package-name Require would only fit one of them.
Requires:       /usr/bin/udevadm
Requires(post): /usr/bin/udevadm

%description
Scans the radio bands you choose and records audio only
for transmissions the scanner actually stops on. Recordings are searchable,
scored for speech and can be transcribed; optional AI noise reduction (GTCRN),
decoders for ACARS, APRS, TETRA, SSTV/CW/RTTY/PSK, VDL2, rtl_433 sensors and
wM-Bus meters, notifications with the recording attached (ntfy, Telegram,
Discord, Slack, Teams, PagerDuty, webhooks, MQTT), a schedule and several
receivers at once are built in.

The interface runs in the web browser (http://127.0.0.1:8765), which the
app opens on start; other devices on the network can use it too when run
with --server. It can check GitHub for new versions if you allow it.

This is a self-contained ("fat") build: its own Python runtime and all
pip-installable dependencies are bundled in /opt/%{name} - nothing from the
system Python is required. RTL-SDR works out of the box, also over the
network (rtl_tcp and experimental SpyServer); HackRF and Airspy through
the bundled libhackrf and libairspy; SDRplay RSPs through the SDRplay API
installed from sdrplay.com; and Airspy HF+ / HydraSDR / bladeRF / PlutoSDR
when their system library is installed (all experimental). External add-ons
work on every supported receiver. MP3 output uses a bundled ffmpeg (a system
ffmpeg is used when present); speech-to-text can be installed from the app.

Not included: SoapySDR-only hardware (LimeSDR, USRP - needs a source
install). See /usr/share/doc/%{name}/packaging-README.md.

%prep
%autosetup -n FalconSDR-%{version}

%build
# Same frozen-bundle rules as packaging/linux-deb/build.sh (AGENTS.md
# gotcha 35): throwaway venv, PyInstaller --onedir, explicit --collect-data
# for runtime-loaded data PyInstaller cannot see, then --self-test on the
# built binary so a silently dropped dependency fails the build here.
python3 -m venv .rpm-venv
.rpm-venv/bin/pip install --upgrade --quiet pip
.rpm-venv/bin/pip install --quiet -r requirements.txt pyinstaller
source packaging/linux-native-libs.sh
collect_native_libs soft
source packaging/linux-tetra.sh
build_tetra "$PWD"
.rpm-venv/bin/pyinstaller \
  --name %{name} \
  --onedir \
  --noconfirm \
  --add-data "%{_builddir}/FalconSDR-%{version}/falconsdr/locale/pl.po:falconsdr/locale" \
  --add-data "%{_builddir}/FalconSDR-%{version}/falconsdr/presets/band_presets.json:falconsdr/presets" \
  --add-data "%{_builddir}/FalconSDR-%{version}/falconsdr/web/static:falconsdr/web/static" \
  --collect-data tzdata \
  --collect-data pyrtlsdrlib \
  --collect-data imageio_ffmpeg \
  --collect-all pip \
  "${NATIVE_ARGS[@]}" \
  "${TETRA_ARGS[@]}" \
  --distpath dist \
  --workpath build-pyinstaller \
  --specpath build-pyinstaller \
  main.py
./dist/%{name}/%{name} --self-test
.rpm-venv/bin/python packaging/collect_licenses.py THIRD-PARTY-LICENSES.txt
append_native_licenses THIRD-PARTY-LICENSES.txt

%install
install -d %{buildroot}/opt/%{name}
cp -r dist/%{name}/. %{buildroot}/opt/%{name}/
install -d %{buildroot}%{_bindir}
cat > %{buildroot}%{_bindir}/%{name} <<'WRAPPER'
#!/bin/sh
exec /opt/falconsdr/falconsdr "$@"
WRAPPER
chmod 755 %{buildroot}%{_bindir}/%{name}
install -D -m 644 packaging/linux-deb/falconsdr.desktop %{buildroot}%{_datadir}/applications/falconsdr.desktop
install -D -m 644 falconsdr/web/static/icon.svg %{buildroot}%{_datadir}/icons/hicolor/scalable/apps/falconsdr.svg
install -D -m 644 packaging/linux-deb/README.md %{buildroot}%{_docdir}/%{name}/packaging-README.md
install -D -m 644 LICENSE %{buildroot}%{_docdir}/%{name}/copyright
install -m 644 THIRD-PARTY-LICENSES.txt %{buildroot}%{_docdir}/%{name}/THIRD-PARTY-LICENSES.txt
install -D -m 644 packaging/linux-deb/60-rtl-sdr.rules %{buildroot}%{_udevrulesdir}/60-rtl-sdr.rules
install -D -m 644 packaging/linux-deb/blacklist-rtl-dvb.conf %{buildroot}%{_modprobedir}/blacklist-rtl-dvb.conf

%post
# Same best-effort, never-hang logic as packaging/linux-deb/postinst
# (AGENTS.md gotcha 35): udev may not be running (container/chroot).
if command -v udevadm >/dev/null 2>&1; then
  timeout 5 udevadm control --reload-rules >/dev/null 2>&1 || true
  timeout 5 udevadm trigger --subsystem-match=usb >/dev/null 2>&1 || true
fi
if command -v rmmod >/dev/null 2>&1; then
  timeout 5 rmmod dvb_usb_rtl28xxu >/dev/null 2>&1 || true
fi
%udev_rules_update

%postun
%udev_rules_update

%files
/opt/%{name}/
%{_bindir}/%{name}
%{_datadir}/applications/falconsdr.desktop
%{_datadir}/icons/hicolor/scalable/apps/falconsdr.svg
%{_docdir}/%{name}/
%{_udevrulesdir}/60-rtl-sdr.rules
%{_modprobedir}/blacklist-rtl-dvb.conf

%changelog
* Fri Jan 01 2027 rafafunt - 1.12.1-1
- 1.12.1: fix transcription worker crash on slotted TranscriptionResult (AttributeError: __dict__) when posting results back to the server; add regression tests for worker transcription, uploads, audio streaming, backup restore, scanner slot lifecycle and recording organizer.

* Thu Dec 31 2026 rafafunt - 1.12.0-1
- 1.12.0: GTCRN neural AI noise reduction add-on (523 KB 16 kHz ONNX model); Raspberry Pi RAM/CPU optimization (halved RSS, faster index & stats); UX/UI overhaul across Listen, Recordings, Schedule, Settings, Add-ons, Channels and Messages; full light-mode Listen readout & waterfall; regional 12/24h clock auto-detection; Blacklist parity with Memory List + Add-ons blacklist warning; responsive pagination, mobile mini-player & Recordings content/duration/worst-quality filters; outer IQ skirt channel detection without edge boost; compact live Decoded messages card on Listen; ACARS/APRS/VDL2/TETRA/ham message formatting & ACARS graduation.

* Sat Dec 26 2026 rafafunt - 1.11.2-1
- 1.11.2: restore missing ANALOG_MODS list in the click-to-listen spectrum bar (fixes empty bar and ReferenceError when changing modulation).

* Sat Dec 26 2026 rafafunt - 1.11.1-1
- 1.11.1: major update - experimental amateur-radio decoders (SSTV with gallery & live preview, CW, RTTY, PSK31/63 via built-in Rust ham-rs); redesigned Statistics with selectable periods, custom date range, per-frequency pages, CSV export and non-blocking computation; Schedule support for built-in decoders; smoother voice audio (squelch holds 0.3 s, smarter software AGC, clickless live RTL-SDR gain changes); full settings backup & restore with config.last-good.json fallback; exact frequencies & 12/24 h clock; 4 GB recording rollover; add-on USB reconnect; click-to-listen fixes (#25, #27) and unobstructed spectrum marker; universal scanner defaults; metadata protection & security hardening.

* Sun Dec 20 2026 rafafunt - 1.10.1-1
- 1.10.1: fix RTL-SDR segmentation fault on USB disconnect / error by skipping set_bias_tee(False) when pyrtlsdr already closed the device, and give each RtlSdrBackend its own num_bytes_read counter so two dongles reading concurrently no longer trigger false short reads (#22).

* Sun Dec 20 2026 rafafunt - 1.10.0-1
- 1.10.0: recordings radio log with last 30 min / last hour / custom from-to time range, persistent searchable notes and UTF-8 CSV export with transcripts (#24); interactive waterfall showing frequency and channel name under the mouse pointer, multi-receiver waterfall selector, and per-listener click-to-listen (audible below trigger level) while scanning and recording continue, with Hold status showing paused bands/windows (#23).

* Sat Dec 12 2026 rafafunt - 1.9.0-1
- 1.9.0: external add-ons (rtl_433, wM-Bus meters, VDL2) on every supported SDR; simultaneous multi-frequency rtl_433 channelizer with live frequency/countdown readout and autolevel; wM-Bus meters add-on with per-meter usage statistics and deduplicated history; experimental SpyServer network receiver and native Airspy HF+ / HydraSDR RFOne / bladeRF / PlutoSDR backends; RTL-SDR Blog V4 Lite (V4L) support (#20); sub-kHz frequency precision in recordings and library (#21); phone touch-slider protection and collapsible quick controls.

* Mon Dec 07 2026 rafafunt - 1.8.0-1
- 1.8.0: notifications with the recording attached, the transcript and a link that opens the recording, only-with-speech and per-folder recording rules, quiet hours, importance and summaries, webhook formats for Slack, Discord, Microsoft Teams, PagerDuty and own JSON templates; FM (wide) modulation; transcription on AMD Radeon GPUs (ROCm) and a model precision setting; fixes (library entries during mp3 transcoding, rtl_tcp Bias-T off on close).

* Tue Nov 24 2026 rafafunt - 1.7.0-1
- 1.7.0: update check (asked once, a reminder per new version, one-click update for the Windows installer and the AppImage), receiver health and a receiver test in Settings with a ready bug report, SDRplay receivers through the SDRplay API (experimental), a speech-aware recording quality score, security fixes (client mode, worker uploads).

* Mon Nov 16 2026 rafafunt - 1.6.0-1
- 1.6.0: add-ons (ACARS, APRS, VDL2, rtl_433 sensors) with a Messages page and statistics, notifications with rules (ntfy, Telegram, Discord and other webhooks, MQTT), a schedule per receiver, evened-out loudness, extra dongles with the same choices as the first, automatic recovery from a crashing RTL-SDR stream.

* Wed Nov 11 2026 rafafunt - 1.5.0-1
- 1.5.0: an RTL-SDR on another computer as a source (rtl_tcp), sortable columns in Channels, a phone-friendly recordings player, picking an existing folder when saving a frequency, a switch for the RTL-SDR stream (Settings > Advanced), digital voice (DMR/C4FM) input fixes, macOS signature re-sealed.

* Sun Nov 01 2026 rafafunt - 1.4.1-1
- 1.4.1: HackRF/Airspy libraries in the macOS builds, the headless receiver installs them, install.sh --from-source updates a checkout and takes --with-sdr-libs.

* Sat Oct 31 2026 rafafunt - 1.4.0-1
- 1.4.0: access method per receiver (librtlsdr or SoapySDR), experimental native HackRF/Airspy, receivers of different kinds scanning together, much lower CPU use, favorites and ZIP download for a selection of recordings, install.sh venv fix (#9).

* Thu Oct 29 2026 rafafunt - 1.3.0-1
- 1.3.0: asynchronous RTL-SDR reads (no dropped samples: the #6 buzz and raised pitch), antenna range per dongle, one transcription model by default, smoother live audio.

* Tue Oct 27 2026 rafafunt - 1.2.0-1
- 1.2.0: Bias-T, several dongles at once (experimental), every dongle listed, DMR add-on certificate fix.

* Mon Oct 26 2026 rafafunt - 1.1.0-1
- 1.1.0: Hold button, optional digital voice (DMR, C4FM), one-line server install.

* Sat Oct 24 2026 rafafunt - 1.0.0-1
- 1.0.0: scan schedule, recency boost in the Receiver panel.

* Fri Oct 23 2026 9M2PJU <9m2pju@gmail.com> - 0.9.0-1
- First RPM packaging (PyInstaller self-contained bundle, mirrors .deb).
