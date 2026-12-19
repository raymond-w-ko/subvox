{ pkgs, user, ... }:
{
  virtualisation.docker.enable = true;
  virtualisation.docker.daemon.settings.live-restore = true;
  users.users.${user}.extraGroups = [ "docker" ];

  environment.systemPackages = with pkgs; [
    vim
    wget
    git
    git-lfs
    gh
  ];

  services.openssh.enable = true;
  services.openssh.settings.AcceptEnv = [
    "TERM"
    "COLORTERM"
  ];
  services.openssh.settings.Macs = [
    "hmac-sha2-512-etm@openssh.com"
    "hmac-sha2-256-etm@openssh.com"
    "umac-128-etm@openssh.com"
    "hmac-sha2-256"
  ];
  services.tailscale.enable = true;
}
