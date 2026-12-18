#pragma once
#include "link.h"
#include "settings.h"
namespace DeviceOta {
OtaPolicy::Report status(bool controller);
bool automatic();
bool setAutomatic(bool enabled);
void showPage(bool open);
bool requestUpdate(bool controller, bool scan);
void begin(Link& link);
void tick(Link& link, const DeviceSettings& settings, bool idle, bool healthy);
bool locked();
bool trial();
bool probing();
bool blockStart();
}
