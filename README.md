Setup on the Pi:
```
sudo apt install python3-pil fonts-dejavu-core
cat /sys/class/graphics/fb1/name      # confirm fb1 is the small LCD (e.g. fb_ili9486)
sudo python3 bedside_clock.py
```
To start it automatically at boot, create /etc/systemd/system/bedside-clock.service:
```
[Unit]
Description=Bedside clock
StartLimitIntervalSec=0

[Service]
ExecStart=/usr/bin/python3 /home/pi/bedside_clock.py
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
```
Then run `sudo systemctl enable --now bedside-clock`, adjusting the path to wherever you saved the script.

Also check that the Pi's timezone is set correctly with timedatectl. If it isn't, use `sudo timedatectl set-timezone America/Indiana/Indianapolis` or whatever zone you're in.
