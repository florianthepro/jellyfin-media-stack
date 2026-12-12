```
sudo hostnamectl set-hostname neuer-name
```

```
sudo crontab -e
```

```
*/5 * * * * [ "$(cat /sys/class/power_supply/AC/online)" -eq 0 ] && /usr/bin/systemctl poweroff
```
---
```
sudo systemctl set-default multi-user. target
```
```
sudo systemct1 stop gdm3
