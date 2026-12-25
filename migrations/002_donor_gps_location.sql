-- ==============================================================================
-- LifeLink Migration 002: Real-Time GPS Location & Consent (Karnataka Coverage)
-- Non-destructive, additive migration for donor_profiles.
-- Run this against your local or cloud MySQL database (lifelink_db).
-- ==============================================================================

USE `lifelink_db`;

ALTER TABLE `donor_profiles`
    ADD COLUMN `village` VARCHAR(100) NULL AFTER `district`,
    ADD COLUMN `latitude` DECIMAL(9, 6) NULL AFTER `pin_code`,
    ADD COLUMN `longitude` DECIMAL(9, 6) NULL AFTER `latitude`,
    ADD COLUMN `location_accuracy_m` DECIMAL(7, 2) NULL AFTER `longitude`,
    ADD COLUMN `location_consent` BOOLEAN NOT NULL DEFAULT FALSE AFTER `location_accuracy_m`,
    ADD COLUMN `location_updated_at` TIMESTAMP NULL AFTER `location_consent`;

-- Indexes for fast Karnataka location, PIN code, and bounding-box GPS queries
ALTER TABLE `donor_profiles`
    ADD INDEX `idx_donors_gps` (`location_consent`, `latitude`, `longitude`),
    ADD INDEX `idx_donors_pin` (`pin_code`),
    ADD INDEX `idx_donors_district` (`district`);
