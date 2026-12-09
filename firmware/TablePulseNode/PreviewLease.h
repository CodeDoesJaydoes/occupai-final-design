#pragma once
#include <stdint.h>
#include <string.h>

// Network-task-only state. Every session has a short lease and a hard bound.
class PreviewLease {
 public:
  char session[37]={};
  uint64_t expires=0,started=0;
  bool active(uint64_t now) const {
    return session[0] && now>=started && now<expires && now-started<110000;
  }
  void update(const char *id,uint32_t ms,uint64_t now) {
    if(!id || strlen(id)!=36 || !ms || ms>3000) {session[0]=0;expires=0;return;}
    if(strcmp(session,id)) {strncpy(session,id,sizeof(session));started=now;}
    expires=now+ms;
  }
};
