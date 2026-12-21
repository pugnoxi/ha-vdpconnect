/* uarttap: sit between an app and a real serial device via a PTY, logging both
 * directions. For capturing the intercom's own door-unlock frame on the user's
 * own device. Usage: uarttap /dev/ttyXXX.real /tmp/uart.log
 * Prints SLAVE=<pts path> so the caller can symlink the original device name to it.
 */
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <fcntl.h>
#include <unistd.h>
#include <termios.h>
#include <time.h>
#include <errno.h>
#include <sys/select.h>

static void setraw(int fd) {
    struct termios t;
    if (tcgetattr(fd, &t) == 0) {
        cfmakeraw(&t);
        cfsetispeed(&t, B9600);
        cfsetospeed(&t, B9600);
        t.c_cflag |= (CLOCAL | CREAD);
        t.c_cc[VMIN] = 1;
        t.c_cc[VTIME] = 0;
        tcsetattr(fd, TCSANOW, &t);
    }
}

static void logbytes(FILE *lg, const char *dir, const unsigned char *b, int n) {
    struct timespec ts;
    clock_gettime(CLOCK_MONOTONIC, &ts);
    double t = ts.tv_sec + ts.tv_nsec / 1e9;
    fprintf(lg, "%.3f %s %2d:", t, dir, n);
    for (int i = 0; i < n; i++) fprintf(lg, " %02x", b[i]);
    fprintf(lg, "\n");
    fflush(lg);
}

int main(int argc, char **argv) {
    if (argc < 3) { fprintf(stderr, "usage: uarttap <realdev> <logfile>\n"); return 2; }
    int real = open(argv[1], O_RDWR | O_NOCTTY);
    if (real < 0) { perror("open real"); return 1; }
    setraw(real);

    int m = posix_openpt(O_RDWR | O_NOCTTY);
    if (m < 0) { perror("posix_openpt"); return 1; }
    if (grantpt(m) != 0 || unlockpt(m) != 0) { perror("grant/unlock"); return 1; }
    char *slave = ptsname(m);
    if (!slave) { perror("ptsname"); return 1; }

    FILE *lg = fopen(argv[2], "w");
    if (!lg) { perror("open log"); return 1; }
    printf("SLAVE=%s\n", slave);
    fflush(stdout);
    fprintf(lg, "# tap on %s, slave %s\n", argv[1], slave);
    fflush(lg);

    unsigned char buf[1024];
    for (;;) {
        fd_set rf;
        FD_ZERO(&rf);
        FD_SET(real, &rf);
        FD_SET(m, &rf);
        int mx = (real > m ? real : m) + 1;
        if (select(mx, &rf, 0, 0, 0) < 0) {
            if (errno == EINTR) continue;
            break;
        }
        if (FD_ISSET(m, &rf)) {               /* app -> device (TX, the commands) */
            int n = read(m, buf, sizeof buf);
            if (n > 0) { logbytes(lg, "TX", buf, n); (void)!write(real, buf, n); }
        }
        if (FD_ISSET(real, &rf)) {            /* device -> app (RX) */
            int n = read(real, buf, sizeof buf);
            if (n > 0) { logbytes(lg, "RX", buf, n); (void)!write(m, buf, n); }
        }
    }
    return 0;
}
