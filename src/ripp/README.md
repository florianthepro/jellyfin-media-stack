```
sudo apt update
sudo apt install -y flatpak gnome-software-plugin-flatpak

sudo flatpak remote-add --if-not-exists flathub https://dl.flathub.org/repo/flathub.flatpakrepo

flatpak install flathub org.freac.freac
flatpak install flathub com.makemkv.MakeMKV
