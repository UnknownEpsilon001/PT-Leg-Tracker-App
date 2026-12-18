#pragma once
#include "link.h"
#include "settings.h"
namespace DeviceOta {
void begin(Link& link);
void tick(Link& link, const DeviceSettings& settings, bool idle, bool healthy);
bool locked();
bool trial();
bool probing();
bool blockStart();
}
