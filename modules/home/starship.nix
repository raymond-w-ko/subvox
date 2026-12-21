{
  config,
  lib,
  osConfig,
  ...
}:
let
  hostName = config.subvox.starship.hostName;
  # Hash only at Nix evaluation time. Pick a hue from the hash, take the HSV
  # colour with 60% saturation, and scale its value to a relative luminance
  # of 0.19. Block text is the terminal's own background (inverted style),
  # so this mid luminance keeps about 4:1 contrast on light themes and 3.7:1
  # on dark themes, for every hue.
  hash = builtins.hashString "sha256" hostName;
  hue = lib.mod (lib.fromHexString (builtins.substring 0 8 hash)) 360;
  sector = builtins.div hue 60;
  fraction = (lib.mod hue 60) / 60.0;
  saturation = 0.6;
  low = 1 - saturation;
  rising = low + saturation * fraction;
  falling = 1 - saturation * fraction;
  shape = builtins.elemAt [
    [
      1
      rising
      low
    ]
    [
      falling
      1
      low
    ]
    [
      low
      1
      rising
    ]
    [
      low
      falling
      1
    ]
    [
      rising
      low
      1
    ]
    [
      1
      low
      falling
    ]
  ] sector;
  # sRGB channel to linear light: cubic fit of the sRGB curve.
  linear = x: x * (0.012522878 + x * (0.682171111 + x * 0.305306011));
  luminance =
    value:
    let
      channels = map (x: linear (value * x)) shape;
    in
    0.2126 * builtins.elemAt channels 0
    + 0.7152 * builtins.elemAt channels 1
    + 0.0722 * builtins.elemAt channels 2;
  # Bisect for the value that gives the target luminance.
  bisect =
    steps: lower: upper:
    let
      middle = (lower + upper) / 2;
    in
    if steps == 0 then
      middle
    else if luminance middle < 0.19 then
      bisect (steps - 1) middle upper
    else
      bisect (steps - 1) lower middle;
  value = bisect 16 0.0 1.0;
  toHexByte =
    x:
    lib.fixedWidthString 2 "0" (lib.toLower (lib.toHexString (builtins.floor (255 * value * x + 0.5))));
  hostColor = if hostName == null then "purple" else "#${lib.concatMapStrings toHexByte shape}";
  # Each block is a colour drawn with inverted style: the colour becomes the
  # background and the terminal's own background becomes the text. Named
  # colours are the terminal's ANSI palette, so the prompt follows the theme.
  block = color: "fg:${color} inverted";
  hostStyle = block hostColor;
in
{
  options.subvox.starship.hostName = lib.mkOption {
    type = lib.types.nullOr lib.types.nonEmptyStr;
    default = osConfig.networking.hostName or null;
    defaultText = lib.literalExpression "osConfig.networking.hostName or null";
    example = "nixvac";
    description = ''
      Hostname used to derive the first prompt block's colour at build time.
      Defaults to the system configuration's hostname. Set this explicitly
      for standalone Home Manager or systems without a declared hostname.
      Null uses the terminal's ANSI purple (colour 5). Starship always
      displays the runtime hostname; no extra command runs to compute its
      colour.
    '';
  };

  config.programs.starship = {
    enable = true;
    enableFishIntegration = true;
    enableBashIntegration = true;
    # Based on Catppuccin Powerline: https://starship.rs/presets/catppuccin-powerline
    # No palette is set, so red, green, ... are the terminal's ANSI colours.
    # A separator  is drawn in the previous block's colour on the next one's.
    settings = {
      "$schema" = "https://starship.rs/config-schema.json";
      format = lib.concatStrings [
        "[](fg:${hostColor})"
        "$os"
        "$username"
        "$hostname"
        "[](fg:${hostColor} bg:red)"
        "$directory"
        "[](fg:red bg:yellow)"
        "$git_branch"
        "$git_status"
        "[](fg:yellow bg:green)"
        "$c"
        "$rust"
        "$golang"
        "$nodejs"
        "$bun"
        "$php"
        "$java"
        "$kotlin"
        "$haskell"
        "$python"
        "[](fg:green bg:cyan)"
        "$conda"
        "[](fg:cyan bg:blue)"
        "$time"
        "[ ](fg:blue)"
        "$cmd_duration"
        "$line_break"
        "$character"
      ];
      os = {
        disabled = false;
        style = hostStyle;
        symbols = {
          Windows = " ";
          Ubuntu = "󰕈 ";
          SUSE = " ";
          Raspbian = "󰐿 ";
          Mint = "󰣭 ";
          Macos = "󰀵 ";
          Manjaro = " ";
          Linux = "󰌽 ";
          Gentoo = "󰣨 ";
          Fedora = "󰣛 ";
          Alpine = " ";
          Amazon = " ";
          Android = " ";
          AOSC = " ";
          Arch = "󰣇 ";
          Artix = "󰣇 ";
          CachyOS = " ";
          CentOS = " ";
          Debian = "󰣚 ";
          Redhat = "󱄛 ";
          RedHatEnterprise = "󱄛 ";
          Void = " ";
        };
      };
      username = {
        show_always = true;
        style_user = hostStyle;
        style_root = hostStyle;
        format = "[$user]($style)";
      };
      hostname = {
        ssh_only = false;
        ssh_symbol = "";
        format = "[@$hostname ]($style)";
        style = hostStyle;
      };
      directory = {
        style = block "red";
        format = "[ $path ]($style)";
        truncation_length = 3;
        truncation_symbol = "…/";
        substitutions = {
          Documents = "󰈙 ";
          Downloads = " ";
          Music = "󰝚 ";
          Pictures = " ";
          Developer = "󰲋 ";
        };
      };
      git_branch = {
        symbol = "";
        style = block "yellow";
        format = "[ $symbol $branch ]($style)";
      };
      git_status = {
        style = block "yellow";
        format = "[($all_status$ahead_behind )]($style)";
      };
      nodejs = {
        symbol = "";
        style = block "green";
        format = "[ $symbol( $version) ]($style)";
      };
      bun = {
        symbol = "";
        style = block "green";
        format = "[ $symbol( $version) ]($style)";
      };
      c = {
        symbol = " ";
        style = block "green";
        format = "[ $symbol( $version) ]($style)";
      };
      rust = {
        symbol = "";
        style = block "green";
        format = "[ $symbol( $version) ]($style)";
      };
      golang = {
        symbol = "";
        style = block "green";
        format = "[ $symbol( $version) ]($style)";
      };
      php = {
        symbol = "";
        style = block "green";
        format = "[ $symbol( $version) ]($style)";
      };
      java = {
        symbol = " ";
        style = block "green";
        format = "[ $symbol( $version) ]($style)";
      };
      jj_bookmark = {
        symbol = "";
        style = block "yellow";
        format = "[ $symbol $bookmark(@$remote)$diverged( \\\\(+$overflow_count others\\\\)) ]($style)";
      };
      jj_status = {
        style = block "yellow";
        format = "[($all )]($style)";
      };
      kotlin = {
        symbol = "";
        style = block "green";
        format = "[ $symbol( $version) ]($style)";
      };
      haskell = {
        symbol = "";
        style = block "green";
        format = "[ $symbol( $version) ]($style)";
      };
      python = {
        symbol = "";
        style = block "green";
        format = "[ $symbol( $version)(\\(#$virtualenv\\)) ]($style)";
      };
      docker_context = {
        symbol = "";
        style = block "cyan";
        format = "[ $symbol( $context) ]($style)";
      };
      conda = {
        symbol = "  ";
        style = block "cyan";
        format = "[$symbol$environment ]($style)";
        ignore_base = false;
      };
      time = {
        disabled = false;
        time_format = "%R";
        style = block "blue";
        format = "[  $time ]($style)";
      };
      line_break = {
        disabled = true;
      };
      character = {
        disabled = false;
        success_symbol = "[❯](bold green)";
        error_symbol = "[❯](bold red)";
        vimcmd_symbol = "[❮](bold green)";
        vimcmd_replace_one_symbol = "[❮](bold purple)";
        vimcmd_replace_symbol = "[❮](bold purple)";
        vimcmd_visual_symbol = "[❮](bold yellow)";
      };
      cmd_duration = {
        show_milliseconds = true;
        format = " in $duration ";
        disabled = false;
        show_notifications = true;
        min_time_to_notify = 45000;
      };
    };
  };
}
