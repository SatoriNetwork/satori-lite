/* A fake docker.exe for tests of satori.bat. It appends its arguments to
   %FAKE_DOCKER%\log and answers from files in that folder: `names` (the
   containers), `running` (the running ones, else `names`) and `binds`. A file
   fail-<command> makes that command fail, printing nothing. Lines go out as
   they are in the files: docker ends them with LF only. */
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#ifdef _WIN32
#include <fcntl.h>
#include <io.h>
#endif
static FILE *in(const char *name, const char *mode) {
    char path[2048];
    snprintf(path, sizeof path, "%s\\%s", getenv("FAKE_DOCKER"), name);
    return fopen(path, mode);
}
static void show(const char *name) {
    int c; FILE *f = in(name, "rb");
    if (!f) return;
    while ((c = fgetc(f)) != EOF) putchar(c);
    fclose(f);
}
static int listed(const char *name) {
    char line[256]; int found = 0; FILE *f = in("names", "rb");
    if (!f) return 0;
    while (fgets(line, sizeof line, f)) {
        line[strcspn(line, "\r\n")] = 0;
        if (!strcmp(line, name)) found = 1;
    }
    fclose(f);
    return found;
}
int main(int argc, char **argv) {
    char fail[256]; FILE *f = in("log", "ab");
#ifdef _WIN32
    _setmode(_fileno(stdout), _O_BINARY);
#endif
    for (int i = 1; i < argc; i++) fprintf(f, "%s%s", i > 1 ? " " : "", argv[i]);
    fputc('\n', f); fclose(f);
    if (argc < 2) return 0;
    snprintf(fail, sizeof fail, "fail-%s", argv[1]);
    if ((f = in(fail, "rb"))) { fclose(f); return 1; }
    if (!strcmp(argv[1], "ps")) {
        int all = argc > 2 && !strcmp(argv[2], "-a");
        f = all ? NULL : in("running", "rb");
        if (f) { fclose(f); show("running"); } else show("names");
    }
    if (!strcmp(argv[1], "inspect")) {
        if (!listed(argv[argc - 1])) return 1;
        show("binds");
    }
    return 0;
}
