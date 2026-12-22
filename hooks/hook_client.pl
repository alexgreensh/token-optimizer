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

sub launcher {
    $SIG{PIPE} = $pipe;    # an ignored signal would survive exec
    for my $b (qw(bash /bin/bash /usr/bin/bash /usr/local/bin/bash /opt/homebrew/bin/bash)) {
        exec {$b} $b, "$root/hooks/python-launcher.sh", "$root/hooks/run.py", @_;
    }
    exit 0;
}

sub direct { launcher(@hook) }

# The system call number of sendmsg, or 0 where it is not known.
sub sendmsg_number {
    return 28 if $mac;
    return 0 unless $^O eq 'linux';
    require Config;
    return 46 if $Config::Config{archname} =~ /^x86_64/;
    return 211 if $Config::Config{archname} =~ /^aarch64/;
    return 0;
}

my $sendmsg = sendmsg_number();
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
    my $ok = socket($sock, 1, 1, 0)
        && connect($sock, $mac ? pack('CCa104', 106, 1, $path) : pack('Sa108', 1, $path));
    if ($here) { chdir $here or chdir $cwd or exit 0 }
    return $ok ? $sock : undef;
}

sub ready {
    my ($sock, $write) = @_;
    my $bits = '';
    vec($bits, fileno($sock), 1) = 1;
    return 0 < ($write ? select(undef, $bits, undef, $WAIT) : select($bits, undef, undef, $WAIT));
}

sub put {
    my ($sock, $data) = @_;
    my $at = 0;
    while ($at < length $data) {
        return unless ready($sock, 1);
        my $n = syswrite($sock, $data, length($data) - $at, $at);
        return unless $n;
        $at += $n;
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
    open(my $fh, '>', $try) or return;
    close $fh;
    utime undef, undef, $try;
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

my $sock = private_dir() ? dial() : undef;
unless ($sock) { start_worker(); direct() }

my $ask = join "\0", 'TOHW3', $root, $cwd, $$, getppid, umask, getpriority(0, 0),
    $pythons, scalar(@hook), @hook, map { "$_=$ENV{$_}" } keys %ENV;
direct() unless put($sock, pack('N', length $ask) . $ask);
my $answer = '';
direct() unless ready($sock, 0) && sysread($sock, $answer, 1) && $answer eq 'R';

# From here a signal ends this process, which the child sees and acts on the
# way a hook acts on the signal itself.
$SIG{TERM} = $SIG{INT} = sub { exit 0 };
$main::committed = 1;    # the loader in hooks.json starts nothing from here on
unless (commit($sock)) { direct() }
while (1) {
    my $n = sysread $sock, my $word, 1;
    next if !defined $n && $! == 4;    # EINTR, by number: %! loads a module
    direct() if $n && $word eq 'X';    # the child ran nothing and read nothing
    exit 0;
}
# end of hook_client.pl
