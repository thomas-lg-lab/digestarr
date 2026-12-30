"""Comment regions every version of configs/config.yml has shipped, as fingerprints."""

# sync_missing_config_keys rewrites a comment region of the user's config.yml only when
# it matches one of these, which is what tells text this project wrote from text the
# user wrote. Regions are named as config.comment_regions names them. Append here
# whenever a comment of configs/config.yml changes (a test names the missing
# fingerprint) and never remove an entry: an install can upgrade from any version.
SHIPPED_COMMENT_FINGERPRINTS: frozenset[str] = frozenset(
    {
        # file-header
        "c0d6b523394dda7f",
        "42266eb874531982",
        "2a60b3595dced395",
        "da0125c215ee70c7",
        "bd72e10854690546",
        "132edb9b2b7be3bb",
        "a88696a67a27eb99",
        "80aa825f1a60ba7f",
        # preamble:tautulli_url
        "c8e83cf9586c4fc2",
        "14c905d7f572042c",
        # tautulli_url
        "9d5401fb4bd91ff7",
        # tautulli_api_key
        "1ddba3d61ce6d36b",
        "29c41403a683d327",
        # preamble:days_back
        "1f58ab87c4b93306",
        "bddaaf2c03ac3aeb",
        "7f7a59728a5ff68a",
        "d6b26049318c95f1",
        # days_back
        "e4e6eedec3ce047d",
        # cron_schedule
        "e8a7ab8f11e3b7fa",
        "9b5baec3d697cbdc",
        # run_once
        "8fc477207a942876",
        # discord_webhook_url
        "831121d65a52786c",
        # plex_url
        "6632400c3c17db1d",
        # plex_server_id
        "79d0ec96a3c041eb",
        # log_level
        "ff7d28022fff4df0",
        # initial_batch_size
        "c41b70c939091a32",
        # excluded_media_types
        "19016847a37ee4f8",
        # enable_healthcheck
        "50b20a4a9443922b",
        # health_host
        "293a1bc402f3af3d",
        # health_port
        "fe837c6cd4cfe8d6",
        # preamble:media_source
        "7c438cee5d93e5b9",
        # media_source
        "e52a92aa88f75192",
        "0663b6254f454f3c",
        "5fda108b5e635e3e",
        # tracearr_url
        "b05f336c090f0d00",
        "0577b73aa1d8eda1",
        "2167a3af2b41088c",
        "1d2cc4bf3c0330d7",
        # tracearr_api_key
        "7e6cca94c55ff3dc",
        # media_server_url
        "b91b4082ffa59427",
        "a9dca476a89104c7",
        # media_server_id
        "55ee7154b3c29112",
        "d7a3c3c1c906c1ab",
        # preamble:tracearr_url
        "fdcba10d8b00a797",
        # include_play_stats
        "63560139be499b24",
        # media_server_type
        "9fa7ca05367364e1",
        "734db6ff2f0111d7",
        # tracearr_server_id
        "fb78e2f5b7a109e4",
    }
)
