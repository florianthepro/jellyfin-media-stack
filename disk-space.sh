#!/usr/bin/env bash
# disk-report.sh – Laufwerke, größte Partition und größte Ordner pro Partition
# Aufruf: sudo bash disk-report.sh

gb()  { awk -v b="${1:-0}" 'BEGIN{printf "%.2f", b/1024^3}'; }
pct() { awk -v u="${1:-0}" -v t="${2:-0}" 'BEGIN{if(t>0) printf "%.1f", u*100/t; else printf "0.0"}'; }

# Gemountete Dateisysteme einlesen (Bind-Mounts nur einmal, nur echte /dev-Geräte)
declare -A seen
PARTS=()
while IFS= read -r line; do
  eval "$line"                      # setzt SOURCE, TARGET, SIZE, USED
  SOURCE=${SOURCE%%\[*}             # Btrfs-Subvolume: /dev/sda2[/@] -> /dev/sda2
  [[ $SOURCE == /dev/* ]] || continue
  [[ -n ${seen[$SOURCE]:-} ]] && continue
  seen[$SOURCE]=1
  PARTS+=("$SOURCE|$TARGET|$SIZE|$USED")
done < <(findmnt -P -b -n -l -o SOURCE,TARGET,SIZE,USED)

# Zuordnung Partition -> physische Disk
disk_of() { lsblk -sr -o NAME,TYPE "$1" 2>/dev/null | awk '$2=="disk"{print "/dev/"$1; exit}'; }

declare -A DUSED
for p in "${PARTS[@]}"; do
  IFS='|' read -r src tgt size used <<< "$p"
  d=$(disk_of "$src")
  [[ -n $d ]] && DUSED[$d]=$(( ${DUSED[$d]:-0} + used ))
done

echo "=== Laufwerke ==="
printf "%-14s %12s %12s %10s\n" "Laufwerk" "Gesamt GB" "Belegt GB" "Belegt %"
while read -r name size type; do
  [[ $type == disk ]] || continue
  dev="/dev/$name"
  used=${DUSED[$dev]:-0}
  printf "%-14s %12s %12s %9s%%\n" "$dev" "$(gb "$size")" "$(gb "$used")" "$(pct "$used" "$size")"
done < <(lsblk -dbrno NAME,SIZE,TYPE)

echo
echo "=== Größte Partition (nach Gesamtgröße) ==="
best=""; bestsize=-1
for p in "${PARTS[@]}"; do
  IFS='|' read -r src tgt size used <<< "$p"
  if (( size > bestsize )); then bestsize=$size; best=$p; fi
done
if [[ -n $best ]]; then
  IFS='|' read -r src tgt size used <<< "$best"
  echo "$src ($tgt): Gesamt $(gb "$size") GB, belegt $(gb "$used") GB ($(pct "$used" "$size") %)"
fi

echo
echo "=== Größter Ordner pro Partition ==="
for p in "${PARTS[@]}"; do
  IFS='|' read -r src tgt size used <<< "$p"
  echo "--- $src ($tgt): belegt $(gb "$used") GB von $(gb "$size") GB ($(pct "$used" "$size") %)"
  top=$(du -x -B1 --max-depth=1 "$tgt" 2>/dev/null | awk -F'\t' -v t="$tgt" '$2 != t' | sort -rn | head -n1)
  if [[ -n $top ]]; then
    fsize=${top%%$'\t'*}
    fpath=${top#*$'\t'}
    echo "    größter Ordner: $fpath  $(gb "$fsize") GB  ($(pct "$fsize" "$size") % der Partition)"
  else
    echo "    kein Ordner ermittelbar"
  fi
done