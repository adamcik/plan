{self}: {
  config,
  lib,
  pkgs,
  ...
}: let
  inherit (lib) mkOption types;
  cfg = config.services.plan;
  packages = self.packages.${pkgs.stdenv.hostPlatform.system};
  instances = lib.filterAttrs (_: instance: instance.enable) cfg.instances;
  unitNames = lib.concatLists (lib.mapAttrsToList (name: instance:
    ["plan-${name}" "plan-${name}-migrate" "plan-${name}-check"]
    ++ lib.optional (instance.refreshCalendar != null) "plan-${name}-refresh"
    ++ lib.mapAttrsToList (snapshot: _: "plan-${name}-snapshot-${snapshot}") instance.snapshots)
  instances);
  instanceType = types.submodule ({name, ...}: {
    options = {
      enable = lib.mkEnableOption "this Plan instance";
      socketPath = mkOption {
        type = types.str;
        readOnly = true;
        default = "/run/plan-${name}/uwsgi.sock";
        description = "Unix socket speaking the uWSGI protocol, not HTTP.";
      };
      socketGroup = mkOption {
        type = types.str;
        readOnly = true;
        default = "plan-${name}-proxy";
        description = "Group granting proxy access to the socket, without access to private instance state.";
      };
      environmentFile = mkOption {
        type = types.nullOr types.str;
        default = null;
        description = ''
          Optional legacy systemd environment file. Prefer credentials for secrets
          and settings for non-secret values. Use a runtime path, not a Nix path literal.
        '';
      };
      credentials = mkOption {
        type = types.attrsOf types.str;
        default = {};
        example = {DJANGO_SECRET_KEY = "/run/secrets/plan-secret-key";};
        description = ''
          Runtime secret-file paths keyed by DJANGO_SECRET_KEY, PGPASSWORD, or
          SENTRY_DSN. systemd loads private copies for every web and management
          unit; Plan reads them directly without exporting secret values.
          Provision files through the host's secret manager, outside the Nix store.
        '';
      };
      settings = mkOption {
        type = types.attrsOf types.str;
        default = {};
        description = ''
          Non-secret application environment settings. Values in environmentFile
          take precedence. Keep STATIC_URL=/_/static/ for the prebuilt assets;
          PLAN_* runtime paths and listener settings are managed by this module.
        '';
      };
      processes = mkOption {
        type = types.ints.positive;
        default = 4;
        description = "Number of uWSGI worker processes.";
      };
      threads = mkOption {
        type = types.ints.positive;
        default = 1;
        description = "Number of threads per uWSGI worker.";
      };
      refreshCalendar = mkOption {
        type = types.nullOr types.str;
        default = null;
        example = "*:0/30";
        description = ''
          Optional systemd calendar for refreshing materialized views. Enable on
          only one instance per database, including when prod and preprod share it.
        '';
      };
      snapshots = mkOption {
        default = {};
        description = ''
          Opt-in recurring full-semester captures, keyed by a short job name.
          Artifacts remain in the instance's private state directory under
          snapshots/JOB. Import requires automaticImport; no retention deletion is performed. Remove
          jobs for past semesters. Jobs remain manual-only until their enable
          option is set; declaring a semester does not activate its timer.
        '';
        type = types.attrsOf (types.submodule {
          options = {
            enable = lib.mkEnableOption "this snapshot job's recurring timer (the capture service remains available for manual runs)";
            year = mkOption {
              type = types.ints.between 1900 9999;
              description = "Academic semester year.";
            };
            type = mkOption {
              type = types.enum ["spring" "fall"];
              description = "Academic semester type.";
            };
            calendar = mkOption {
              type = types.str;
              default = "weekly";
              description = "systemd OnCalendar expression; cadence is independent of acquisition.";
            };
            capture = mkOption {
              type = types.str;
              default = "ntnu";
              description = "Source adapter registered in TIMETABLE_CAPTURES.";
            };
            jobs = mkOption {
              type = types.listOf types.str;
              default = [];
              description = "Source-owned jobs to capture; empty uses the adapter's default plan, including its discovery dependencies.";
            };
            automaticImport = mkOption {
              type = types.bool;
              default = false;
              description = "Decode and import only this job's complete capture. Creates a missing semester; apply database migrations explicitly before enabling.";
            };
            maxDeletePercent = mkOption {
              type = types.ints.between 0 100;
              default = 10;
              description = "Maximum automatic deletion percentage per entity type; exceeding it rolls back the entire import.";
            };
          };
        });
      };
    };
  });
  environment = name: instance:
    instance.settings
    // {
      DJANGO_SETTINGS_MODULE = "plan.settings";
      PLAN_BASE_DIR = "/var/lib/plan-${name}";
      PLAN_CACHE_DIR = "/var/cache/plan-${name}";
      PLAN_STATIC_ROOT = cfg.staticRoot;
      STATIC_URL = "/_/static/";
      PLAN_UWSGI_STATIC_ROOT = cfg.staticRoot;
      PLAN_UWSGI_LISTENER = "socket";
      PLAN_UWSGI_HTTP = "unused";
      PLAN_UWSGI_SOCKET = instance.socketPath;
      PLAN_UWSGI_SOCKET_OWNER = "plan-${name}:${instance.socketGroup}";
      PLAN_UWSGI_PROCESSES = toString instance.processes;
      PLAN_UWSGI_THREADS = toString instance.threads;
      SSL_CERT_FILE = "${pkgs.cacert}/etc/ssl/certs/ca-bundle.crt";
      PYTHONDONTWRITEBYTECODE = "1";
    };
  serviceConfig = name: instance: {
    User = "plan-${name}";
    Group = "plan-${name}";
    EnvironmentFile = lib.optional (instance.environmentFile != null) instance.environmentFile;
    LoadCredential = lib.mapAttrsToList (credential: path: "${credential}:${path}") instance.credentials;
    WorkingDirectory = "/var/lib/plan-${name}";
    StateDirectory = "plan-${name}";
    CacheDirectory = "plan-${name}";
    StateDirectoryMode = "0750";
    CacheDirectoryMode = "0750";
    UMask = "0027";
    NoNewPrivileges = true;
    PrivateTmp = true;
    PrivateDevices = true;
    ProtectSystem = "strict";
    ProtectHome = true;
    ProtectKernelTunables = true;
    ProtectKernelModules = true;
    ProtectControlGroups = true;
    RestrictSUIDSGID = true;
    RestrictAddressFamilies = ["AF_UNIX" "AF_INET" "AF_INET6"];
    CapabilityBoundingSet = "";
  };
  commandUnit = name: instance: description: command: {
    inherit description;
    wants = ["network-online.target"];
    after = ["network-online.target"];
    environment = environment name instance;
    # Database writes require an explicit operator action, not a rebuild.
    restartIfChanged = false;
    serviceConfig =
      serviceConfig name instance
      // {
        Type = "oneshot";
        ExecStart = "${packages.plan-manage}/bin/manage ${command}";
      };
  };
in {
  options.services.plan = {
    instances = mkOption {
      type = types.attrsOf instanceType;
      default = {};
      description = "Independently configured Plan deployments with isolated users and directories.";
    };
    staticRoot = mkOption {
      type = types.str;
      readOnly = true;
      default = "${packages.plan-static}/static";
      description = "Matching immutable static assets to serve at /_/static/.";
    };
  };

  config = lib.mkIf (instances != {}) {
    assertions =
      [
        {
          assertion = lib.length unitNames == lib.length (lib.unique unitNames);
          message = "Plan instance names must not collide with another instance's migrate, check, or refresh units.";
        }
        {
          assertion = let
            groups = lib.concatLists (lib.mapAttrsToList (name: instance: ["plan-${name}" instance.socketGroup]) instances);
          in
            lib.length groups == lib.length (lib.unique groups);
          message = "Plan instance names must not collide with another instance's proxy group.";
        }
      ]
      ++ lib.mapAttrsToList (name: instance: {
        assertion =
          builtins.match "[a-z][a-z0-9-]{0,20}" name
          != null
          && (instance.environmentFile == null || lib.hasPrefix "/" instance.environmentFile);
        message = "Plan instance names must match [a-z][a-z0-9-]{0,20} so user and proxy-group names fit within 32 characters, and environmentFile must be absolute when set.";
      })
      instances
      ++ lib.mapAttrsToList (_: instance: {
        assertion = lib.all (credential:
          lib.elem credential ["DJANGO_SECRET_KEY" "PGPASSWORD" "SENTRY_DSN"]
          && lib.hasPrefix "/" instance.credentials.${credential}
          && !(lib.hasPrefix builtins.storeDir instance.credentials.${credential})) (lib.attrNames instance.credentials);
        message = "Plan credentials must be DJANGO_SECRET_KEY, PGPASSWORD, or SENTRY_DSN with absolute runtime paths outside the Nix store.";
      })
      instances
      ++ lib.concatLists (lib.mapAttrsToList (_: instance:
        lib.mapAttrsToList (job: snapshot: {
          assertion =
            builtins.match "[a-z][a-z0-9-]{0,30}" job
            != null
            && lib.all (value: builtins.match "[a-zA-Z0-9_.-]+" value != null) ([snapshot.capture] ++ snapshot.jobs);
          message = "Plan snapshot names must match [a-z][a-z0-9-]{0,30}; capture and job labels must contain only letters, digits, _, ., or -.";
        })
        instance.snapshots)
      instances);

    users.users = lib.mapAttrs' (name: _:
      lib.nameValuePair "plan-${name}" {
        isSystemUser = true;
        group = "plan-${name}";
      })
    instances;
    users.groups = lib.mkMerge (lib.mapAttrsToList (name: instance: {
        "plan-${name}" = {};
        "${instance.socketGroup}" = {};
      })
      instances);

    systemd.services = lib.mkMerge (lib.mapAttrsToList (name: instance:
      {
        "plan-${name}" = {
          description = "Plan web instance ${name}";
          wantedBy = ["multi-user.target"];
          wants = ["network-online.target"];
          after = ["network-online.target"];
          environment = environment name instance;
          serviceConfig =
            serviceConfig name instance
            // {
              ExecStart = "${packages.plan-web}/bin/plan-uwsgi";
              RuntimeDirectory = "plan-${name}";
              RuntimeDirectoryMode = "0755";
              SupplementaryGroups = [instance.socketGroup];
              Restart = "on-failure";
              RestartSec = 5;
              TimeoutStopSec = 45;
            };
        };
        "plan-${name}-migrate" =
          commandUnit name instance
          "Apply Plan database migrations for ${name}" "migrate --noinput";
        "plan-${name}-check" =
          commandUnit name instance
          "Check Plan configuration and migrations for ${name}" "migrate --check";
      }
      // lib.optionalAttrs (instance.refreshCalendar != null) {
        "plan-${name}-refresh" =
          commandUnit name instance
          "Refresh Plan materialized views for ${name}" "refresh_materialized_views";
      }
      // lib.mapAttrs' (job: snapshot:
        lib.nameValuePair "plan-${name}-snapshot-${job}" (lib.recursiveUpdate
          (commandUnit name instance "Archive Plan semester ${job} for ${name}"
            ("run_semester_snapshot --year ${toString snapshot.year} --type ${snapshot.type}"
              + " --directory /var/lib/plan-${name}/snapshots/${job} --capture ${snapshot.capture}"
              + lib.concatMapStrings (selected: " --job ${selected}") snapshot.jobs
              + lib.optionalString snapshot.automaticImport " --import-snapshot --create --max-delete-percent ${toString snapshot.maxDeletePercent}"))
          {serviceConfig.TimeoutStartSec = "6h";}))
      instance.snapshots)
    instances);

    systemd.timers =
      (lib.mapAttrs' (name: instance:
        lib.nameValuePair "plan-${name}-refresh" {
          wantedBy = ["timers.target"];
          timerConfig = {
            OnCalendar = instance.refreshCalendar;
            Persistent = true;
            RandomizedDelaySec = "3m";
          };
        }) (lib.filterAttrs (_: instance: instance.refreshCalendar != null) instances))
      // lib.foldlAttrs (timers: name: instance:
        timers
        // lib.mapAttrs' (job: snapshot:
          lib.nameValuePair "plan-${name}-snapshot-${job}" {
            wantedBy = ["timers.target"];
            timerConfig = {
              OnCalendar = snapshot.calendar;
              Persistent = true;
              RandomizedDelaySec = "15m";
            };
          })
        (lib.filterAttrs (_: snapshot: snapshot.enable) instance.snapshots)) {}
      instances;
  };
}
