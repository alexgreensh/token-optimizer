# Hand one hook firing to the warm hook worker, or run it the ordinary way.
#
# Usage: perl hook_client.pl PLUGIN_ROOT CWD SCRIPT [ARGS...]
# hooks.json reads this file whole and evals it, so an update that is replacing
# it cannot stop a hook: without the last line below it takes the ordinary way.
#
# Perl only because it starts in a fraction of the time Python needs. It never
# reads the hook's input and never sees its output: it passes its own stdin,
# stdout and stderr to the worker's child, then waits. Every decision about the
# hook itself stays in the Python code.
#
# States: connecting -> asked -> offered -> committed -> done.
# "committed" is one sendmsg that carries the three descriptors. Before it
# nothing has run and stdin is untouched, so every failure execs the ordinary
# launcher. After it the ordinary path starts only if the child says it ran
# nothing. So a hook never runs twice. Full state machine:
# docs/state-machines/hook-worker.md
use strict;
no warnings;

my ($root, $cwd, @hook) = @ARGV;
exit 0 unless defined $root && @hook;
my $pipe = $SIG{PIPE} || 'DEFAULT';
$SIG{PIPE} = 'IGNORE';
my $mac = $^O eq 'darwin';
my $WAIT = 0.1;    # longest silence accepted before committing, seconds
my $REST = 180;    # how long a silent worker is left alone, seconds

sub launcher {
    # Bash ends 127 on a missing file, which the host shows as a hook error.
    exit 0 unless -r "$root/hooks/python-launcher.sh";
    $SIG{PIPE} = $pipe;    # an ignored signal would survive exec
    for my $b (qw(bash /bin/bash /usr/bin/bash /usr/local/bin/bash /opt/homebrew/bin/bash)) {
        exec {$b} $b, "$root/hooks/python-launcher.sh", "$root/hooks/run.py", @_;
    }
    exit 0;
}

sub direct { launcher(@hook) }

# The system call numbers of sendmsg and gettimeofday, or none where they are
# not known.
sub call_numbers {
    return (28, 116) if $mac;
    return unless $^O eq 'linux';
    require Config;
    return (46, 96) if $Config::Config{archname} =~ /^x86_64/;
    return (211, 169) if $Config::Config{archname} =~ /^aarch64/;
    return;
}

my ($sendmsg, $gettimeofday) = call_numbers();
my $base = $ENV{XDG_CACHE_HOME} || '';
$base = ($ENV{HOME} || '') . '/.cache' unless $base =~ m{^/};
my $dir = "$base/token-optimizer/hook-worker";
direct() if !$sendmsg || !$ENV{HOME} || -e "$dir/off";

# What the launcher's choice of Python depends on: the PATH folders that hold
# one (the rule of _python_candidate_paths in python-launcher.sh) and the files
# there. A version manager's stand-in picks a version per project, so then the
# project counts too. Nothing for a relative folder: that needs the launcher.
sub pythons {
    my ($list, $stand_in, %seen) = ('', 0);
    for my $folder (split /:/, $ENV{PATH} || '', -1) {
        next if $seen{$folder}++;
        for my $name (qw(python3 python py python3.exe python.exe py.exe)) {
            my $file = ($folder eq '' ? '.' : $folder) . "/$name";
            my @st = stat $file;
            next unless @st && -x _ && $st[7];
            return unless $folder =~ m{^/};
            my ($to, $start, $fh) = (scalar(readlink $file), '');
            $stand_in = 1 if defined $to && $to !~ m{(?:^|/)py[^/]*$};
            $stand_in = 1 if open($fh, '<', $file) && sysread($fh, $start, 2) && $start eq '#!';
            $list .= "$folder $st[0] $st[1] $st[7] $st[9]\n";
            last;
        }
    }
    return $stand_in ? "$list$cwd" : $list;
}

my $pythons = pythons();
direct() unless defined $pythons;

# One worker per plugin root, priority, choice of Python, interpreter-start
# setting and macOS app (privacy permissions belong to the app that started a
# process). The worker checks the full values again, so a collision only costs
# the shortcut.
my @names = sort grep {
    /^(?:PYTHON|LD_|DYLD_|LC_|LANG|PYENV_|MISE_|ASDF_|TOKEN_OPTIMIZER_PYTHON|__CFBundleIdentifier)/ && !/^PYTHON(?:UTF8|IOENCODING|PYCACHEPREFIX)$/
} keys %ENV;
my $hash = 5381;
$hash = ($hash * 33 + ord) % 4294967296
    for split //, join "\0", 3, $root, getpriority(0, 0), $pythons, map { "$_=$ENV{$_}" } @names;
my $name = sprintf 'w%08x', $hash;

sub private_dir {
    my @st = lstat $dir;
    return @st && -d _ && $st[4] == $< && !($st[2] & 077);
}

# Connect by short relative name when the full path does not fit sockaddr_un.
sub dial {
    my ($here, $path) = (undef, "$dir/$name");
    if (length($path) > 100) {
        opendir($here, '.') or return;
        chdir $dir or return;
        $path = $name;
    }
    my $sock;
    # F_SETFL, O_NONBLOCK: no call on this socket ever waits by itself. A frozen
    # worker would hold a write, and on Linux a full queue holds the connect.
    my $ok = socket($sock, 1, 1, 0)
        && fcntl($sock, 4, $mac ? 4 : 2048)
        && connect($sock, $mac ? pack('CCa104', 106, 1, $path) : pack('Sa108', 1, $path));
    if ($here) { chdir $here or chdir $cwd or exit 0 }
    return $ok ? $sock : undef;
}

sub ready {
    my ($sock, $write, $limit) = @_;
    my $bits = '';
    vec($bits, fileno($sock), 1) = 1;
    return 0 < ($write ? select(undef, $bits, undef, $limit) : select($bits, undef, undef, $limit));
}

# Seconds with their fraction. Time::HiRes would cost a module load per hook.
sub now {
    my $time = "\0" x 16;
    syscall($gettimeofday, $time, 0, 0);    # macOS writes through a third pointer too
    my ($s, $us) = unpack 'ql', $time;
    return $s + $us / 1e6;
}

# Not there yet: interrupted, or the call would have had to wait. By number,
# because %! loads a module. 35 is macOS, 11 is Linux.
sub again { return $! == 4 || $! == ($mac ? 35 : 11) }

# All of it within $WAIT, whatever its size and however slowly it is taken.
# 0 when the worker kept us waiting, undef when the socket failed.
sub put {
    my ($sock, $data) = @_;
    my ($at, $end) = (0);
    while ($at < length $data) {
        my $n = syswrite($sock, $data, length($data) - $at, $at);
        if ($n) { $at += $n; next }
        return unless !defined $n && again();
        my $now = now();
        $end ||= $now + $WAIT;
        my $left = $end - $now;
        return 0 if $left <= 0 || $left > 2 * $WAIT;    # over, or the clock was set back
        return 0 unless ready($sock, 1, $left);
    }
    return 1;
}

# One byte with stdin, stdout and stderr attached. The kernel takes it whole or
# not at all.
sub commit {
    my ($sock) = @_;
    my $byte = 'G';
    my $iov = pack 'PQ', $byte, 1;
    my ($control, $message);
    if ($mac) {
        $control = pack 'LllL3', 24, 0xffff, 1, 0, 1, 2;
        $message = pack 'QLx4Plx4PLl', 0, 0, $iov, 1, $control, length $control, 0;
    } else {
        $control = pack 'QllL3x4', 28, 1, 1, 0, 1, 2;
        $message = pack 'QLx4PQPQlx4', 0, 0, $iov, 1, $control, length $control, 0;
    }
    return 1 == syscall($sendmsg, fileno($sock), $message, 0);
}

sub touch {
    my ($file) = @_;
    open(my $fh, '>', $file) or return;
    close $fh;
    return utime undef, undef, $file;
}

# Start a worker for the next hook. One attempt per 20 s, so a worker that
# cannot start costs one stat per hook and never a process per hook.
sub start_worker {
    my $try = "$dir/$name.try";
    my @st = stat $try;
    return if @st && abs(time - $st[9]) < 20;
    unless (-d $dir) {
        my $old = umask 077;
        mkdir $_ for $base, "$base/token-optimizer", $dir;
        umask $old;
    }
    return unless private_dir();
    touch($try) or return;
    my $pid = fork;
    return unless defined $pid;
    if ($pid) { waitpid $pid, 0; return }
    exit 0 if fork;
    open STDIN, '<', '/dev/null';
    open STDOUT, '>', '/dev/null';
    open STDERR, '>', '/dev/null';
    $ENV{TOKEN_OPTIMIZER_HOOK_WORKER_START} = join ',', @names;
    $ENV{TOKEN_OPTIMIZER_HOOK_WORKER_PYTHONS} = $pythons;
    $ENV{PYTHONUTF8} = 1;
    $ENV{PYTHONIOENCODING} = 'utf-8';
    launcher('hooks/hook_worker.py', $dir, $name);
}

# A worker that kept one hook waiting is left alone for $REST, so the next ones
# do not wait too. Then one hook tries it, and the others keep away meanwhile. A
# worker that is well removes the mark itself.
my $private = private_dir();
my $slow = "$dir/$name.slow";
my $retry;
if ($private and my @st = stat $slow) {
    direct() if abs(time - $st[9]) < $REST;
    $retry = touch($slow);
}
sub too_slow { touch($slow); direct() }

my $sock = $private ? dial() : undef;
unless ($sock) { unlink $slow if $retry; start_worker(); direct() }

my $ask = join "\0", 'TOHW3', $root, $cwd, $$, getppid, umask, getpriority(0, 0),
    $pythons, scalar(@hook), @hook, map { "$_=$ENV{$_}" } keys %ENV;
my $sent = put($sock, pack('N', length $ask) . $ask);
defined $sent ? too_slow() : direct() unless $sent;
too_slow() unless ready($sock, 0, $WAIT);
unlink $slow if $retry;
my $answer = '';
direct() unless sysread($sock, $answer, 1) && $answer eq 'R';

# From here a signal ends this process, which the child sees and acts on the
# way a hook acts on the signal itself.
$SIG{TERM} = $SIG{INT} = sub { exit 0 };
$main::committed = 1;    # the loader in hooks.json starts nothing from here on
unless (commit($sock)) { direct() }
while (1) {
    ready($sock, 0, undef);
    my $n = sysread $sock, my $word, 1;
    next if !defined $n && again();
    direct() if $n && $word eq 'X';    # the child ran nothing and read nothing
    exit 0;
}
# end of hook_client.pl
