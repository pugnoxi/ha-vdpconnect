/* Single-threaded shims for __sync builtins missing on ARMv5. Named via asm() so
 * clang does not treat the C definitions as its builtins. */
unsigned int  s_cas4(volatile unsigned int *p, unsigned int o, unsigned int n) asm("__sync_val_compare_and_swap_4");
unsigned short s_cas2(volatile unsigned short *p, unsigned short o, unsigned short n) asm("__sync_val_compare_and_swap_2");
unsigned char s_cas1(volatile unsigned char *p, unsigned char o, unsigned char n) asm("__sync_val_compare_and_swap_1");
unsigned int  s_tas4(volatile unsigned int *p, unsigned int n) asm("__sync_lock_test_and_set_4");
unsigned char s_tas1(volatile unsigned char *p, unsigned char n) asm("__sync_lock_test_and_set_1");
void s_rel1(volatile unsigned char *p) asm("__sync_lock_release_1");
void s_rel4(volatile unsigned int *p) asm("__sync_lock_release_4");
unsigned int  s_faa4(volatile unsigned int *p, unsigned int n) asm("__sync_fetch_and_add_4");

unsigned int  s_cas4(volatile unsigned int *p, unsigned int o, unsigned int n){ unsigned int v=*p; if(v==o)*p=n; return v; }
unsigned short s_cas2(volatile unsigned short *p, unsigned short o, unsigned short n){ unsigned short v=*p; if(v==o)*p=n; return v; }
unsigned char s_cas1(volatile unsigned char *p, unsigned char o, unsigned char n){ unsigned char v=*p; if(v==o)*p=n; return v; }
unsigned int  s_tas4(volatile unsigned int *p, unsigned int n){ unsigned int v=*p; *p=n; return v; }
unsigned char s_tas1(volatile unsigned char *p, unsigned char n){ unsigned char v=*p; *p=n; return v; }
void s_rel1(volatile unsigned char *p){ *p=0; }
void s_rel4(volatile unsigned int *p){ *p=0; }
unsigned int  s_faa4(volatile unsigned int *p, unsigned int n){ unsigned int v=*p; *p=v+n; return v; }
