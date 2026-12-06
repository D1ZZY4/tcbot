-- MTProto session state: retention of expired leases.

CREATE OR REPLACE FUNCTION %SCHEMA%.prune_expired_mtproto_state() RETURNS integer
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'pg_catalog', '%SCHEMA%'
    AS $$
DECLARE
    v_removed integer := 0;
BEGIN
    DELETE FROM %SCHEMA%.mtproto_state
    WHERE expires_at IS NOT NULL
      AND expires_at <= extract(epoch FROM clock_timestamp())::bigint;

    GET DIAGNOSTICS v_removed = ROW_COUNT;

    IF v_removed > 0 THEN
        INSERT INTO %SCHEMA%.audit_events (event_key, entity_type, entity_id, payload)
        VALUES ('retention.applied', 'retention_policy', 'mtproto_state',
                jsonb_build_object('removed', v_removed,
                                   'rule', 'expired lease'));
    END IF;

    RETURN v_removed;
END;
$$;
