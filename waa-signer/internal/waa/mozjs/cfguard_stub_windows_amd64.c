#if defined(_WIN32) && defined(__x86_64__) && defined(WAA_ZIG_CFGUARD_STUB)
/*
 * Zig 0.17.1 bundles mingw-w64's mingw_cfguard_support.c without the assembly
 * definition of __guard_dispatch_icall_dummy, causing lld-link to fail with:
 *   undefined symbol: __guard_dispatch_icall_dummy
 *
 * Provide the standard mingw-w64 no-CFGuard x86_64 tail-call dispatcher only
 * when build.ps1 detects the missing symbol and defines WAA_ZIG_CFGUARD_STUB.
 */
__asm__(
    ".text\n"
    ".globl __guard_dispatch_icall_dummy\n"
    "__guard_dispatch_icall_dummy:\n"
    "    jmp *%rax\n"
);
#endif
