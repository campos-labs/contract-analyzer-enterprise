ALTER TABLE cae_domain.focal_policies
    ADD COLUMN policy_version smallint NOT NULL DEFAULT 1,
    ADD COLUMN party text CHECK (party IN ('contratante', 'contratada'));

-- Preserva o sentido de filtros e posições de políticas já publicadas.
ALTER TABLE cae_domain.focal_policies
    ALTER COLUMN policy_version SET DEFAULT 2;
