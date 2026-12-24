#!/usr/bin/perl
# A proxy in front of Docker's socket that reports Docker API version 1.24: the
# "Api-Version" header of every answer and the "ApiVersion" field of /version are
# rewritten to 1.24 (same length as 1.xx, so no Content-Length changes).
# usage: apiproxy.pl LISTEN_SOCKET UPSTREAM_SOCKET
use strict; use warnings;
use IO::Socket::UNIX; use IO::Select;
my ($listen, $up) = @ARGV;
unlink $listen;
my $srv = IO::Socket::UNIX->new(Local => $listen, Listen => 64) or die "listen: $!";
chmod 0600, $listen;
$SIG{CHLD} = 'IGNORE';
while (my $c = $srv->accept) {
    my $pid = fork();
    next if $pid;
    my $u = IO::Socket::UNIX->new(Peer => $up) or exit 1;
    my $sel = IO::Select->new($c, $u);
    while (my @r = $sel->can_read) {
        for my $fh (@r) {
            my $n = sysread($fh, my $buf, 65536);
            if (!$n) { exit 0 }
            if ($fh == $u) {
                $buf =~ s/(Api-Version: )1\.\d\d/${1}1.24/ig;
                $buf =~ s/("ApiVersion":\s*")1\.\d\d(")/${1}1.24$2/g;
            }
            my $to = $fh == $c ? $u : $c;
            my $off = 0;
            while ($off < length $buf) {
                my $w = syswrite($to, $buf, length($buf) - $off, $off) or exit 0;
                $off += $w;
            }
        }
    }
    exit 0;
}
