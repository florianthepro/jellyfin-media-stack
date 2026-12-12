```
sudo crontab -e
```

```
*/5 * * * * [ "$(cat /sys/class/power_supply/AC/online)" -eq 0 ] && /usr/bin/systemctl poweroff
```
