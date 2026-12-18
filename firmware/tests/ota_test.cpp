#include "../pt-leg-controller/ota_policy.h"
#include <cassert>
#include <cstdio>
#include <random>
using namespace OtaPolicy;

static void number(uint8_t* b, uint32_t x) {
  for (int i=3; i>=0; --i) { b[i]=uint8_t(x); x>>=8; }
}

int main() {
  uint8_t buffer[2048];
  unsigned cuts = 0;
  for (uint32_t size : {1668544u, 1933152u, 0x1e0000u, 0x300000u}) {
    const uint32_t blocks = (size + sizeof buffer - 1) / sizeof buffer;
    for (uint32_t fail = 0; fail <= blocks; ++fail) {
      uint32_t count = 0;
      auto reader = [&](uint32_t offset, uint8_t* dst, size_t n) {
        assert(dst == buffer && offset == count && n && n <= sizeof buffer && n <= size-offset);
        return offset / sizeof buffer != fail;
      };
      auto consume = [&](const uint8_t*, size_t n) { count += n; return true; };
      bool complete = readBack(size, buffer, sizeof buffer, reader, consume);
      assert(complete == (fail == blocks));
      if (complete) assert(count == size);
      else { assert(count == fail * sizeof buffer); ++cuts; }
    }
  }
  printf("OTA: %u interrupted flash readback positions rejected\n", cuts);
  assert(!canCommit(OTA_BUILD, OTA_BUILD, true, true));
  assert(!canCommit(0x80000000u, 0x80000000u, true, true));
  uint8_t h[Prefix] = {'M','F','O','1',1};
  number(h+5, 2);
  number(h+9, 0x1e0000);
  h[Signed] = 71;
  assert(accepts(h, sizeof h, 1, 1, 0x1e0000));
  assert(!accepts(h, sizeof h, 2, 1, 0x1e0000));
  assert(!accepts(h, sizeof h, 1, 1, 0x1dffff));
  assert(!accepts(h, sizeof h, 1, 2, 0x300000));
  for (size_t n=0;n<Prefix;++n) assert(!accepts(h,n,1,1,0x300000));
  h[119]=1;
  assert(!accepts(h,sizeof h,1,1,0x300000));
  h[119]=0;
  std::mt19937 rng(18);
  for (unsigned i=0;i<10000;++i) {
    uint32_t now = UINT32_MAX-i*47;
    assert(leaseFresh(now+PeerMs-1,now));
    assert(!leaseFresh(now+PeerMs,now));
    uint32_t version = OTA_BUILD + 1 + i;
    assert(canCommit(version, version, true, true));
    assert(!canCommit(version, version-1, true, true));
    assert(!canCommit(version, 0, true, true));
    assert(!canCommit(version, version, false, true));
    assert(!canCommit(version, version, true, false));
    BootProof proof;
    assert(proof.check(now, now, true) == Decision::Wait);
    assert(proof.check(now, now+14999, false) == Decision::Wait);
    assert(proof.check(now, now+15000, true) == Decision::Wait);
    assert(proof.check(now, now+29999, true) == Decision::Wait);
    assert(proof.check(now, now+30000, true) == Decision::Confirm);
    BootProof late;
    assert(late.check(now, now+60000, true) == Decision::Wait);
    assert(late.check(now, now+75000, true) == Decision::Revert);
    assert(late.check(now, now+75001, false) == Decision::Revert);
    Delay idle;
    assert(!idle.reached(true, now, IdleMs));
    assert(!idle.reached(true, now+IdleMs-1, IdleMs));
    assert(!idle.reached(false, now+IdleMs, IdleMs));
    assert(!idle.reached(true, now+IdleMs+1, IdleMs));
    assert(idle.reached(true, now+IdleMs*2+1, IdleMs));
    Permit lock;
    assert(lock.update(now,true,true,true) == GrantS3);
    assert(!lock.update(now+InstallMs,true,true,true));
    assert(!lock.update(now+InstallMs+1,true,true,true));
    assert(!lock.update(now+InstallMs+2,true,false,false));
    assert(lock.update(now+InstallMs+3,true,false,true)==GrantCYD);
    assert(!lock.update(now+InstallMs+4,false,false,true));
    for (unsigned step=0;step<100;++step) {
      unsigned bits = rng();
      now += rng()%20000;
      uint8_t previous = lock.grant;
      uint8_t grant = lock.update(now,bits&1,bits&2,bits&4);
      assert(!grant || ((bits&1) && !lock.timedOut));
      assert(!grant || !previous || grant==previous);
      assert(!grant || (grant==GrantS3 && (bits&2)) || (grant==GrantCYD && (bits&4)));
    }
  }
  puts("OTA: 10000 rollover/timeouts and 1000000 permit transitions passed");
}
