#!/usr/bin/perl
# A stub standing where the container engine's socket stood (FT-013 part 2).
#   stub.pl error SOCKET LOG   answers every request with HTTP 500 and a JSON message
#   stub.pl hang  SOCKET LOG   accepts every connection and reads requests but never answers
# One line per request in LOG (whole seconds, core perl has no Time::HiRes here): "<epoch> <METHOD> <PATH>" (hang: also "<epoch> accept" per connection).
# Only core perl modules: the machine image has perl and no python.
use strict;
use warnings;
use IO::Socket::UNIX;

my ($mode, $path, $log) = @ARGV;
die "usage: stub.pl error|hang SOCKET LOG\n" unless $mode && $path && $log && $mode =~ /^(error|hang)$/;
unlink $path;
my $srv = IO::Socket::UNIX->new(Local => $path, Type => SOCK_STREAM, Listen => 128) or die "bind $path: $!\n";
chmod 0660, $path;
open(my $lf, '>>', $log) or die "log: $!\n";
select((select($lf), $| = 1)[0]);
$SIG{CHLD} = 'IGNORE';
$SIG{TERM} = sub { unlink $path; exit 0 };

while (my $c = $srv->accept) {
    my $pid = fork();
    die "fork: $!" unless defined $pid;
    if ($pid == 0) {
        close $srv;
        printf $lf "%d accept\n", time() if $mode eq 'hang';
        my $buf = '';
        while (1) {
            my $n = sysread($c, $buf, 65536, length $buf);
            last unless $n;
            while ($buf =~ /\r\n\r\n/) {
                my ($head, $rest) = split(/\r\n\r\n/, $buf, 2);
                my ($line) = split(/\r\n/, $head);
                my ($method, $target) = split(/ /, $line);
                printf $lf "%d %s %s\n", time(), $method, $target;
                my $len = $head =~ /^content-length:\s*(\d+)/mi ? $1 : 0;
                my $chunked = $head =~ /^transfer-encoding:\s*chunked/mi;
                if ($mode eq 'error') {
                    my $body = '{"message":"stub: internal error"}';
                    my $conn = $chunked ? 'close' : 'keep-alive';
                    syswrite($c, "HTTP/1.1 500 Internal Server Error\r\nContent-Type: application/json\r\n"
                        . "Content-Length: " . length($body) . "\r\nConnection: $conn\r\n\r\n$body");
                    exit 0 if $chunked;
                }
                # consume a body with a known length; in hang mode nothing is ever written back
                while (length($rest) < $len) {
                    my $m = sysread($c, $rest, 65536, length $rest);
                    exit 0 unless $m;
                }
                $buf = substr($rest, $len);
            }
        }
        exit 0;
    }
    close $c;
}
