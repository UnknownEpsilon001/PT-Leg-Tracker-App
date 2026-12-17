#pragma once
#include "session.h"

// A lost service can stop a cycle. Reconnecting cannot start one.
// [TH] เมื่อการเชื่อมต่อหาย ให้หยุดรอบ การต่อกลับเองไม่มีสิทธิ์เริ่มรอบใหม่
class MotionGuard {
 public:
  bool locked() const { return panelRequired; }

  bool lostLink(bool active, uint32_t wifi, bool server, bool displayLost) {
    if (!active) {
      connection = 0;
      hadServer = false;
      return false;
    }
    bool lost = displayLost || (connection && wifi != connection) || (hadServer && !server);
    if (wifi) connection = wifi;
    hadServer |= server;
    return lost;
  }

  void stop(SessionSM& session, uint32_t now) {
    panelRequired = true;
    session.cancelQueuedStart();
    if (session.confirming()) session.cancelConfirm(now);
    else if (session.running()) session.requestStop(now);
    // Never use requestStop on Fault: it would power a recovery stroke.
  }

  bool panelStart(const SessionSM& session, bool blocked) {
    if (blocked || session.faulted() || session.running()) return false;
    panelRequired = false;
    return true;
  }

 private:
  uint32_t connection = 0;
  bool hadServer = false;
  bool panelRequired = false;
};
