## Control script

* a rust program that runs continuously
    * optimized for flash size
        * stays PIE executable
        * keeps its error messages
        * panic can abort immediately
* restarted if it exits
    * after 1 minute wait
    * indefinitely
* supports HTTPS
    * requires TLS 1.3
    * supports and prefers post-quantum key exchange
    * the trusted CAs are built-in from nixpkgs
    * supports HTTP2
    * validates TLS certificates and timestamps
    * follows redirects
    * uses DoH using a random server from the providers

* treat the system clock as synced if the [time sync](#time-sync) ran successfully in the past 120 minutes (measured by the monotonic time)
    * not persisted across restarts

* uses IPv6 first and falls back to IPv4
    * Happy Eyeballs, RFC 8305
    * also applied to UDP

* whenever `flock` is used:
    * exclusive
    * non-blocking
    * opened without following symlinks
    * the lock file is never deleted

### Providers

* see [providers](./providers.md)

### Upgrade process

* any error in any of the steps will abort the run
* if it takes more than 10 minutes => abort

* take an flock on `/tmp/control-script-sysupgrade.lock`
    * if failed => abort
    * if the upgrade process is aborted or finished, release the lock
* check if the system clock is synced. if not => abort
* delete the `/tmp/control-script-sysupgrade.bin` if it exists
* if the free memory (`MemAvailable` in `/proc/meminfo`) is less than 8MiB => abort
* fetch the latest commit hash
    * POST `github.com/sashee/tl-mr6400-router.git/git-upload-pack`
    * Git-Protocol: version=2
    * `ls-refs`
    * extract the hash from the response for `refs/heads/main`
* if the latest commit hash equals the first line of `/etc/build-info` => abort
* get the sysupgrade image file
    * GET `releases/download/build-<sha>/sysupgrade.bin`
    * save it to `/tmp/control-script-sysupgrade.bin`
        * abort if the file already exists
        * if there is any failure at or after this point in the script, delete this file
    * if the received bytes exceed 8MiB => abort the download
* check the file with `sysupgrade -T <file>`
* from this point, the file is not deleted
* timeout coverage ends here
* install with `sysupgrade <file>`

### Services

#### Time sync

* after starting and then every 60 minutes after the previous run finished
* if the run is not successful then it is retried every minute

* take an flock on `/tmp/control-script-time-sync.lock`
    * if failed => abort
    * if the time sync is aborted or finished, release the lock

* it randomly chooses 2 distinct sets of providers
    * each set contains a provider for DoH and a provider for NTS
    * an operator can not be chosen more than once across all picks
* for each set
    * all TLS traffic bypasses time checks for the received TLS certificates
    * all DNS resolution uses the DoH server in the set
    * resolve the IP address of the NTS
    * get the NTS session tokens
    * get the authenticated time from the NTP
        * if the reply is not valid (stratum 0 or 16, leap indicator 3) => error
    * calculate the offset using the NTP formula
        * ((T2 − T1) + (T3 − T4)) / 2
            * T1 and T4 are the system time when the request was sent and when the response arrived
            * T2 and T3 are the server's receive and transmit timestamps
    * check the received timestamp (T3)
        * if it's before a known floor (nixpkgs.lastModified) => error
        * retroactively verify all the TLS certificates used for verification
    * any error => error
    * if it takes more than 1 minute => error
* if the offsets do not agree within 10 seconds => error
* if the system clock is synchronized and any |offset| > 10 seconds => error
* finally => step the system time by the median of the received offsets

#### Upgrades

##### Manually-triggered upgrade

* a command that can be run via SSH

* runs the [time sync](#time-sync)
    * if it fails, it is retried up to 10 times with 5 seconds of waiting between the runs
* runs the [upgrade process](#upgrade-process)

##### Auto upgrade

* once per UTC day
* when the system clock shows 02:16 UTC

#### Status LEDs

* warning signal:
    * blink signal1, turn off signal2 and signal3

* runs every minute
* for any error or if it takes more than 30 seconds
    * kill all processes started by it
    * switch to the warning signal
    * abort

* `uqmi -t 5000 -s -d /dev/cdc-wdm0 --get-serving-system`
* if `registration` != `registered`
    * warning signal
    * finish the run
* `uqmi -t 5000 -s -d /dev/cdc-wdm0 --get-signal-info`
* rsrp to number of LEDs:
    * < -110 => 0
    * [-110, -100) => 1
    * [-100, -90) => 2
    * >= -90 => 3
* turn on that many signalX, turn off the rest
