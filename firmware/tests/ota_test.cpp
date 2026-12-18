#include "../pt-leg-controller/ota_policy.h"
#include <cassert>
#include <cstdio>
#include <cstdlib>
#include <random>
using namespace OtaPolicy;

static void number(uint8_t* b, uint32_t x) {
  for (int i=3; i>=0; --i) { b[i]=uint8_t(x); x>>=8; }
}

// Host fault injection. A reset discards the in-flight work, not flash.
// The ESP boot ROM and flash controller are outside this simulation.
static void interruptedTransfers() {
  uint8_t block[2048];
  unsigned rejected = 0;
  for (uint32_t size : {1675152u, 1935872u, 0x1e0000u, 0x300000u}) {
    unsigned blocks = (size + sizeof block - 1) / sizeof block;
    for (unsigned fail=0; fail<=blocks; ++fail) {
      for (unsigned mode=0; mode<4; ++mode) {
        uint32_t persisted = 0;
        unsigned progress = 0, reads = 0;
        bool live = true;
        bool done = transfer(size, block, sizeof block,
          [&](uint8_t*, size_t n) {
            assert(n && n <= sizeof block && persisted+n <= size);
            bool inject = reads++ == fail;
            if (inject && mode==1) live=false; // loss of UART grant after read
            return !(inject && mode==0); // short TCP read / disconnect
          },
          [&](uint8_t*, size_t n) {
            assert(live);
            if (persisted / sizeof block == fail && mode==2) {
              persisted += n/2; // interrupted flash page
              return false;
            }
            persisted += n;
            return true;
          },
          [&]() { return live; },
          [&](uint8_t percent) {
            assert(percent >= progress && percent <= 100);
            assert(percent == persisted * 100u / size);
            progress = percent;
            if (mode==3 && reads == fail+1) live=false; // loss just after write
          });
        assert(done == (fail==blocks));
        if (done) assert(persisted == size && progress == 100);
        else {
          ++rejected;
          if (mode<2) assert(persisted == fail*sizeof block);
        }
      }
    }
  }
  printf("OTA: %u network, grant and interrupted write failures rejected\n", rejected);
}

// Only model the two app slots and the selection boundary. On hardware the
// bootloader owns otadata and the fallback after a pending image resets.
static void powerCuts(std::mt19937& rng) {
  uint8_t flash[2][8193], image[8193], buf[2048];
  for (unsigned run=0; run<10000; ++run) {
    unsigned active = rng()%2, spare = active^1;
    memset(flash,0x55,sizeof flash);
    memset(image,0xA5,sizeof image);
    uint32_t pos=0;
    unsigned cut=rng()%10;
    unsigned at = rng()%sizeof image;
    bool ok = transfer(sizeof image, buf, sizeof buf,
      [&](uint8_t* data, size_t n) {
        if (cut==0 && at<pos+n) return false;
        memcpy(data,image+pos,n);
        return true;
      },
      [&](uint8_t* data, size_t n) {
        if (cut==1 && at<pos+n) {
          memcpy(flash[spare]+pos,data,at-pos);
          return false;
        }
        memcpy(flash[spare]+pos,data,n);
        pos += n;
        return true;
      }, [](){return true;}, [](uint8_t){});
    if (cut==2) flash[spare][at] ^= 1;
    pos=0;
    ok = ok && readBack(sizeof image,buf,sizeof buf,
      [&](uint32_t offset,uint8_t* data,size_t n) {
        if (cut==3 && at<offset+n) return false;
        memcpy(data,flash[spare]+offset,n);
        return true;
      },
      [&](uint8_t* data,size_t n) {
        bool same = !memcmp(data,image+pos,n);
        pos+=n;
        return same;
      });
    assert(ok == (cut>=4));
    // 4: peer went silent, 5: lost NVS write, 6: lock revoked before selection.
    uint32_t start=rng(), version=OTA_BUILD+1;
    CommitBarrier b;
    assert(!b.ready(start,start));
    ok = ok && b.ready(start+2500,cut==4 ? start : start+2500) &&
         canCommit(version,cut==5 ? 0 : version,cut!=6,true);
    assert(ok == (cut>=7));
    if (ok) {
      BootProof proof;
      Decision result=Decision::Wait;
      // 7: reset during trial. 8: repeated interruptions. 9: healthy boot.
      unsigned until = cut==7 ? rng()%15000 : 75000;
      for (uint32_t t=0; t<=until && result==Decision::Wait; t+=500)
        result=proof.check(start,start+t,cut!=8 || t%10000!=0);
      assert(result==(cut==7 ? Decision::Wait : cut==8 ? Decision::Revert : Decision::Confirm));
      if (result==Decision::Confirm) active=spare;
    }
    for (uint8_t byte : flash[active]) assert(byte==(cut==9 ? 0xA5 : 0x55));
  }
  puts("OTA: 10000 two-slot reset, abort, probation and recovery simulations passed");
}

int main(int argc, char** argv) {
  std::mt19937 rng(argc>1 ? unsigned(std::strtoul(argv[1],nullptr,10)) : 18);
  powerCuts(rng);
  interruptedTransfers();
  Report s3, cyd;
  s3.version = cyd.version = OTA_BUILD;
  assert(mayTap(s3,cyd));
  for (uint8_t s : {Checking, Waiting, Downloading, Verifying, Restarting, Testing}) {
    s3.stage = s;
    assert(!mayTap(s3,cyd) && !mayTap(cyd,s3));
  }
  for (uint8_t a : {Standby, Current, Available, Confirmed, Failed, NoRelease, Blocked})
    for (uint8_t b : {Standby, Current, Available, Confirmed, Failed, NoRelease, Blocked}) {
      s3.stage = a;
      cyd.stage = b;
      assert(mayTap(s3, cyd));
    }
  s3.stage = Downloading; cyd.stage = Waiting;
  assert(focus(s3,cyd)==0 && focus(cyd,s3)==1);
  s3.stage = Failed;
  assert(focus(s3,cyd)==1);
  cyd.stage = Current;
  assert(focus(s3,cyd)==0 && mayTap(s3,cyd));
  cyd.request = Scan;
  assert(!mayTap(s3,cyd));
  assert(!mutual(Healthy) && !mutual(64) && mutual(Healthy|64));
  Report board;
  board.version = OTA_BUILD;
  board.stage = Available;
  for (uint32_t i=0; i<10000; ++i) {
    board.next = OTA_BUILD+1+i;
    assert(manualAllowed(Scan, board, true, false));
    assert(!manualAllowed(Scan, board, false, false));
    assert(!shouldInstall(true, Scan, board.next));
    assert(!shouldInstall(false, 0, board.next));
    assert(shouldInstall(true, 0, board.next));
    assert(manualAllowed(board.next, board, true, true));
    assert(!manualAllowed(board.next, board, true, false));
    assert(!manualAllowed(board.next, board, false, true));
    assert(!manualAllowed(board.next+1, board, true, true));
    assert(!shouldInstall(false, board.next, board.next+1));
    assert(shouldInstall(false, board.next, board.next));
    board.stage = Failed;
    assert(!manualAllowed(board.next, board, true, true));
    board.stage = Available;
  }
  puts("OTA: 10000 manual checks, stale releases and auto-off policies passed");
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
  for (unsigned i=0;i<10000;++i) {
    uint32_t now = UINT32_MAX-i*47;
    assert(leaseFresh(now+PeerMs-1,now));
    assert(!leaseFresh(now+PeerMs,now));
    CommitBarrier barrier;
    assert(!barrier.ready(now,now-500));
    assert(!barrier.ready(now+2300,now+1799));
    assert(!barrier.ready(now+2500,now+2299));
    assert(!barrier.ready(now+5000,now+2500));
    assert(barrier.ready(now+5010,now+5000));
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
    assert(proof.check(now, now+30000, true) == Decision::Wait); // stalled loop
    for (uint32_t t=30500; t<45000; t+=500)
      assert(proof.check(now, now+t, true) == Decision::Wait);
    assert(proof.check(now, now+45000, true) == Decision::Confirm);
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
