#include "cores/BobiGuiGate.h"
#include "cores/BobiOpenGate.h"

#include <algorithm>
#include <cassert>
#include <deque>
#include <iostream>
#include <map>
#include <mutex>
#include <string>
#include <vector>

namespace
{
constexpr int WINDOW_INVALID = 9999;
constexpr int WINDOW_HOME = 10000;
constexpr int WINDOW_VIDEO_NAV = 10025;
constexpr int WINDOW_STARTUP_ANIM = 10099;
constexpr int WINDOW_FULLSCREEN_VIDEO = 12005;
constexpr int WINDOW_SCREENSAVER = 12900;
constexpr int WINDOW_PYTHON_START = 13000;
constexpr int WINDOW_PYTHON_END = 13099;
constexpr int GUI_MSG_WINDOW_INIT = 1;
constexpr int ACTION_ERROR = 1;
constexpr int LOGDEBUG = 0;
constexpr int LOGINFO = 1;
constexpr int LOGWARNING = 2;
constexpr int LOGERROR = 3;

using CCriticalSection = std::recursive_mutex;

struct CLog
{
  template <typename... Args>
  static void Log(int, const char*, Args&&...) {}
};

struct CAction
{
  explicit CAction(int) {}
};

struct CGUIMessage
{
  CGUIMessage(int msg, int sender, int control, int p1, int p2)
      : m_msg(msg), m_sender(sender), m_control(control), m_p1(p1), m_p2(p2) {}
  void SetStringParams(const std::vector<std::string>& p) { m_params = p; }
  int m_msg, m_sender, m_control, m_p1, m_p2;
  std::vector<std::string> m_params;
};

struct CGUIWindow
{
  int id{WINDOW_INVALID};
  int prev{WINDOW_INVALID};
  bool dialog{false};
  bool dialogRunning{false};
  bool canActivate{true};
  int initCount{0};
  int GetPreviousWindow() const { return prev; }
  bool CanBeActivated() const { return canActivate; }
  bool IsDialog() const { return dialog; }
  bool IsDialogRunning() const { return dialogRunning; }
  bool OnMessage(CGUIMessage& msg)
  {
    if (msg.m_msg == GUI_MSG_WINDOW_INIT)
      ++initCount;
    return true;
  }
};

struct CGUIDialog : CGUIWindow
{
  void Open(const std::string&) { dialogRunning = true; }
};

struct CSingleExit
{
  explicit CSingleExit(CCriticalSection&) {}
};

struct CWinSystemStub
{
  CCriticalSection m_gfx;
  CCriticalSection& GetGfxContext() { return m_gfx; }
};

struct CGUIControlsInfoProviderStub
{
  int nextWindow{WINDOW_INVALID};
  int previousWindow{WINDOW_INVALID};
  void SetNextWindow(int w) { nextWindow = w; }
  void SetPreviousWindow(int w) { previousWindow = w; }
};

struct CInfoProvidersStub
{
  CGUIControlsInfoProviderStub controls;
  CGUIControlsInfoProviderStub& GetGUIControlsInfoProvider() { return controls; }
};

struct CGUIInfoManagerStub
{
  CInfoProvidersStub providers;
  CInfoProvidersStub& GetInfoProviders() { return providers; }
};

struct CGUIAudioManagerStub
{
  void PlayActionSound(const CAction&) {}
};

struct CGUIComponentStub
{
  CGUIInfoManagerStub info;
  CGUIAudioManagerStub audio;
  CGUIInfoManagerStub& GetInfoManager() { return info; }
  CGUIAudioManagerStub& GetAudioManager() { return audio; }
};

struct CServiceBroker
{
  static CWinSystemStub* GetWinSystem()
  {
    static CWinSystemStub win;
    return &win;
  }
  static CGUIComponentStub* GetGUI()
  {
    static CGUIComponentStub gui;
    return &gui;
  }
};

struct CSkinInfoStub
{
  int GetStartWindow() const { return WINDOW_HOME; }
};
CSkinInfoStub g_skinStub;
CSkinInfoStub* g_SkinInfo = &g_skinStub;

struct CPasswordManagerStub
{
  void SetMediaSourcePath(const std::string&) {}
  bool CheckMenuLock(int) { return true; }
} g_passwordManager;

constexpr int WINDOW_START = 9998;

class CGUIWindowManager
{
public:
  std::map<int, CGUIWindow*> m_mapWindows;
  std::vector<CGUIWindow*> m_activeDialogs;
  std::deque<int> m_windowHistory;
  bool m_hasModal{false};

  void Register(CGUIWindow* w) { m_mapWindows[w->id] = w; }
  CGUIWindow* GetWindow(int id) const
  {
    auto it = m_mapWindows.find(id);
    return it == m_mapWindows.end() ? nullptr : it->second;
  }
  int GetActiveWindow() const { return m_windowHistory.empty() ? WINDOW_INVALID : m_windowHistory.back(); }
  bool IsWindowActive(int id) const { return GetActiveWindow() == id; }
  bool HasModalDialog(bool) const { return m_hasModal; }
  void MarkDirty() {}
  void CloseWindowSync(CGUIWindow*, int = WINDOW_INVALID) {}
  void ClearWindowHistory() { m_windowHistory.clear(); }
  void AddToWindowHistory(int newWindowID) { m_windowHistory.emplace_back(newWindowID); }
  void ActivateWindow(int iWindowID, const std::string& strPath = "")
  {
    std::vector<std::string> params;
    if (!strPath.empty())
      params.push_back(strPath);
    ActivateWindow_Internal(iWindowID, params, false, false);
  }

  void Remove(int id);
  void PreviousWindow();
  void ActivateWindow_Internal(int iWindowID, const std::vector<std::string>& params,
                               bool swappingWindows, bool force = false);
};

#include "actual_window_manager.inc"

bool fail(const char* label)
{
  std::cerr << "FAIL " << label << "\n";
  return false;
}
} // namespace

int main()
{
  CGUIWindowManager wm;
  CGUIWindow home{WINDOW_HOME}, videos{WINDOW_VIDEO_NAV}, picker{13000},
      otherPy{13005}, fullscreen{WINDOW_FULLSCREEN_VIDEO}, screensaver{WINDOW_SCREENSAVER};
  CGUIDialog filterDialog;
  filterDialog.id = 13001;
  filterDialog.dialog = true;
  for (CGUIWindow* w : {&home, &videos, &picker, &otherPy, &fullscreen, &screensaver,
                        static_cast<CGUIWindow*>(&filterDialog)})
    wm.Register(w);

  auto& openGate = CBobiOpenGate::Get();
  auto& guiGate = CBobiGuiGate::Get();

  const std::string reqA(32, 'a');
  const std::string reqB(32, 'b');
  const std::string instA = "11111111-1111-1111-1111-111111111111";
  const std::string instB = "22222222-2222-2222-2222-222222222222";

  // Invalid anchor window IDs must be rejected.
  assert(!guiGate.ArmReturnAnchor(WINDOW_VIDEO_NAV, reqA, instA, 1));
  assert(!guiGate.ArmReturnAnchor(WINDOW_FULLSCREEN_VIDEO, reqA, instA, 1));
  assert(!guiGate.ArmReturnAnchor(13100, reqA, instA, 1));
  assert(!guiGate.ArmReturnAnchor(13000, "short", instA, 1));

  // === Scenario A: Normal Stop returns directly to anchored SourceSelect (13000) ===
  wm.ClearWindowHistory();
  wm.ActivateWindow(WINDOW_HOME);
  wm.ActivateWindow(WINDOW_VIDEO_NAV);
  wm.ActivateWindow(13000);
  const uint64_t epoch0 = openGate.Epoch();
  assert(openGate.Reserve(epoch0, reqA));
  assert(openGate.Claim(reqA));
  const uint64_t epochA = openGate.Epoch();
  wm.ActivateWindow(WINDOW_FULLSCREEN_VIDEO);
  assert(guiGate.ArmReturnAnchor(13000, reqA, instA, epochA));
  assert(guiGate.Snapshot().returnAnchor.active && guiGate.Snapshot().returnAnchor.valid);

  // Opening a modal dialog or screensaver must not invalidate the anchor.
  wm.ActivateWindow(13001);
  assert(guiGate.Snapshot().returnAnchor.active && guiGate.Snapshot().returnAnchor.valid);
  wm.ActivateWindow(WINDOW_SCREENSAVER);
  assert(guiGate.Snapshot().returnAnchor.active && guiGate.Snapshot().returnAnchor.valid);
  wm.PreviousWindow(); // exit screensaver back to 12005
  assert(wm.GetActiveWindow() == WINDOW_FULLSCREEN_VIDEO);

  // Normal STOP terminal leaves anchor valid -> PreviousWindow pops 12005 -> 13000.
  guiGate.InvalidateReturnAnchorForTerminal(instA, "STOP");
  const int initsBeforeA = picker.initCount;
  wm.PreviousWindow();
  if (wm.GetActiveWindow() != 13000 || picker.initCount != initsBeforeA + 1)
    return fail("Scenario A normal stop did not return to 13000"), 1;

  // === Scenario A2: Re-pick on returned 13000 -> second play -> Stop returns to 13000 ===
  assert(openGate.Reserve(epochA, reqB));
  guiGate.InvalidateReturnAnchorForOpen(reqB, openGate.Epoch());
  assert(!guiGate.Snapshot().returnAnchor.valid); // old anchor invalidated on new reserve
  assert(openGate.Claim(reqB));
  guiGate.InvalidateReturnAnchorForOpen(reqB, openGate.Epoch());
  const uint64_t epochB = openGate.Epoch();
  wm.ActivateWindow(WINDOW_FULLSCREEN_VIDEO);
  assert(guiGate.ArmReturnAnchor(13000, reqB, instB, epochB));
  wm.PreviousWindow();
  if (wm.GetActiveWindow() != 13000)
    return fail("Scenario A2 second play stop did not return to 13000"), 1;

  // Explicit Back on 13000 retires anchor permanently and returns to 10025.
  wm.PreviousWindow();
  if (wm.GetActiveWindow() != WINDOW_VIDEO_NAV || guiGate.Snapshot().returnAnchor.active)
    return fail("Scenario A3 explicit Back on 13000 did not retire anchor"), 1;

  // === Scenario B1: 0ms Independent External Takeover -> immediate Stop NEVER shows 13000 ===
  wm.ClearWindowHistory();
  wm.ActivateWindow(WINDOW_HOME);
  wm.ActivateWindow(WINDOW_VIDEO_NAV);
  wm.ActivateWindow(13000);
  const uint64_t epochBeforeB1 = openGate.Epoch();
  assert(openGate.Reserve(epochBeforeB1, reqA));
  assert(openGate.Claim(reqA));
  const uint64_t epochB1 = openGate.Epoch();
  wm.ActivateWindow(WINDOW_FULLSCREEN_VIDEO);
  assert(guiGate.ArmReturnAnchor(13000, reqA, instA, epochB1));
  const int initsBeforeB1 = picker.initCount;
  // Independent player B opens via untagged OpenFile -> OpenGate::Claim("") + InvalidateReturnAnchorForOpen.
  // Note: even BEFORE InvalidateReturnAnchorForOpen runs, Epoch() increment alone causes ShouldSkipHistoryWindow=true!
  assert(openGate.Claim(""));
  // Immediate Stop 0ms later (no Python polling!) -> PreviousWindow MUST skip & erase 13000!
  wm.PreviousWindow();
  if (wm.GetActiveWindow() != WINDOW_VIDEO_NAV)
    return fail("Scenario B1 takeover stop wrongly returned to 13000"), 1;
  if (picker.initCount != initsBeforeB1)
    return fail("Scenario B1 picker should never initialize after takeover"), 1;
  if (std::find(wm.m_windowHistory.begin(), wm.m_windowHistory.end(), 13000) != wm.m_windowHistory.end())
    return fail("Scenario B1 stale 13000 remained in history"), 1;

  // Scenario B1b: Minimal stack [13000, 12005] -> takeover Stop falls cleanly to Home (10000).
  wm.ClearWindowHistory();
  wm.ActivateWindow(13000);
  const uint64_t epochB1b0 = openGate.Epoch();
  assert(openGate.Reserve(epochB1b0, reqA));
  assert(openGate.Claim(reqA));
  wm.ActivateWindow(WINDOW_FULLSCREEN_VIDEO);
  assert(guiGate.ArmReturnAnchor(13000, reqA, instA, openGate.Epoch()));
  assert(openGate.Claim(""));
  wm.PreviousWindow();
  if (wm.GetActiveWindow() != WINDOW_HOME)
    return fail("Scenario B1b minimal stack takeover stop did not land on Home"), 1;

  // === Scenario B2: Direct navigation away from fullscreen strips 13000 from history ===
  wm.ClearWindowHistory();
  wm.ActivateWindow(WINDOW_HOME);
  wm.ActivateWindow(WINDOW_VIDEO_NAV);
  wm.ActivateWindow(13000);
  assert(openGate.Reserve(openGate.Epoch(), reqA));
  assert(openGate.Claim(reqA));
  wm.ActivateWindow(WINDOW_FULLSCREEN_VIDEO);
  assert(guiGate.ArmReturnAnchor(13000, reqA, instA, openGate.Epoch()));
  wm.ActivateWindow(WINDOW_VIDEO_NAV); // User jumped directly back to movie directory
  if (guiGate.Snapshot().returnAnchor.active)
    return fail("Scenario B2 ActivateWindow(10025) did not retire anchor"), 1;
  if (std::find(wm.m_windowHistory.begin(), wm.m_windowHistory.end(), 13000) != wm.m_windowHistory.end())
    return fail("Scenario B2 13000 remained in history after leaving"), 1;

  // === Scenario C1: NATURAL_EOF invalidates anchor -> Stop/exit never returns to 13000 ===
  wm.ClearWindowHistory();
  wm.ActivateWindow(WINDOW_HOME);
  wm.ActivateWindow(WINDOW_VIDEO_NAV);
  wm.ActivateWindow(13000);
  assert(openGate.Reserve(openGate.Epoch(), reqA));
  assert(openGate.Claim(reqA));
  wm.ActivateWindow(WINDOW_FULLSCREEN_VIDEO);
  assert(guiGate.ArmReturnAnchor(13000, reqA, instA, openGate.Epoch()));
  guiGate.InvalidateReturnAnchorForTerminal(instA, "NATURAL_EOF");
  wm.PreviousWindow();
  if (wm.GetActiveWindow() != WINDOW_VIDEO_NAV)
    return fail("Scenario C1 NATURAL_EOF wrongly returned to 13000"), 1;

  // === Scenario C2: Seamless playlist next (BeginBobiInstance) -> B Stop never returns to 13000 ===
  wm.ClearWindowHistory();
  wm.ActivateWindow(WINDOW_HOME);
  wm.ActivateWindow(WINDOW_VIDEO_NAV);
  wm.ActivateWindow(13000);
  assert(openGate.Reserve(openGate.Epoch(), reqA));
  assert(openGate.Claim(reqA));
  wm.ActivateWindow(WINDOW_FULLSCREEN_VIDEO);
  assert(guiGate.ArmReturnAnchor(13000, reqA, instA, openGate.Epoch()));
  guiGate.InvalidateReturnAnchorForInstance(instB);
  guiGate.InvalidateReturnAnchorForTerminal(instB, "STOP");
  wm.PreviousWindow();
  if (wm.GetActiveWindow() != WINDOW_VIDEO_NAV)
    return fail("Scenario C2 playlist next stop wrongly returned to 13000"), 1;

  // === Scenario D: Unanchored WindowXML (13005) & Remove(13000) safety ===
  wm.ClearWindowHistory();
  wm.ActivateWindow(WINDOW_HOME);
  wm.ActivateWindow(13005);
  wm.ActivateWindow(WINDOW_FULLSCREEN_VIDEO);
  wm.PreviousWindow();
  if (wm.GetActiveWindow() != 13005)
    return fail("Scenario D unanchored WindowXML 13005 was disturbed"), 1;

  wm.ClearWindowHistory();
  wm.ActivateWindow(WINDOW_HOME);
  wm.ActivateWindow(13000);
  assert(openGate.Reserve(openGate.Epoch(), reqA));
  assert(openGate.Claim(reqA));
  wm.ActivateWindow(WINDOW_FULLSCREEN_VIDEO);
  assert(guiGate.ArmReturnAnchor(13000, reqA, instA, openGate.Epoch()));
  wm.Remove(13000);
  if (guiGate.Snapshot().returnAnchor.active)
    return fail("Scenario D Remove(13000) left dangling anchor"), 1;

  std::cout << "return anchor production window-manager contract tests passed\n";
  return 0;
}
