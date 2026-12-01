# Stationary dialog glass resume

A Kodi dialog may submit only one frame when the renderer's private mode is
re-enabled. Sampling that mode only after `eglSwapBuffers` leaves that frame's
barrier disabled. Waiting for another positive observation can then keep the
service in `probe` until its timeout, even after the native renderer is enabled.

The barrier now reads the private mode before capture, once for each frame that
contains a barrier. Ordinary telemetry remains limited to 2 Hz; an enabled-state
or glass-present transition publishes immediately so a stationary first frame
can be observed. No keys, window reopening, timers, or extra frames are injected.

The service records the validated swap counter before arming a resumed probe.
The baseline grants no live permission. Live still requires a fresh positive
quad sample with a higher counter, on a supported surface. Expired data may
supply a counter baseline but cannot supply live evidence. Window, process,
sample identity, probe timeout, and one-off-query restrictions remain in force.

`PACKAGED_RENDERER` binds the current binary independently of the historical
`REFINED_RENDERER`. Historical hashes and exact old opt-in units remain
recognized. The current packaged binary and boot guard still require their
exact hashes, the completed signed installation, compatible host, validated
materials, and the user's existing opt-in.

The host regression includes the actual renderer C source, redirects all
private runtime files to its output directory, and uses a surfaceless EGL
pbuffer. It follows the local Kodi `CGUITextureGLES::Begin/End` binding order,
checks real pixels and GL state, and resumes inside the 500 ms telemetry period.
With host GLES2/EGL development libraries installed, run:

```sh
sh ui/liquid_glass/test_resume.sh /tmp/bobbi-glass-resume-test
```

`CPPFLAGS`, `LDFLAGS`, and `LDLIBS` can point to local, uninstalled GL libraries.
The test never writes the host's real `/run/bobbi-glass`.

Local Mesa rendering and service-observer regressions establish the first-frame
behavior. The AM6B+ Mali GUI, same-window focus and appearance transitions still
require device acceptance. These local results do not establish HDMI or video
plane behavior, HDR/Dolby Vision output, or a device pass.
