-- ==============================================================================
-- LifeLink Migration 003: Expo Push Notification Device Tokens
-- Stores validated Expo push tokens (ExponentPushToken[...]) securely per user.
-- Never store private Firebase service account credentials in MySQL or APK.
-- Safe to run multiple times (idempotent).
-- ==============================================================================

CREATE TABLE IF NOT EXISTS `device_tokens` (
    `id` INT AUTO_INCREMENT PRIMARY KEY,
    `user_id` INT NOT NULL,
    `token` VARCHAR(255) NOT NULL,
    `platform` ENUM('android', 'ios', 'web') NOT NULL DEFAULT 'android',
    `device_label` VARCHAR(120) NULL,
    `is_active` BOOLEAN NOT NULL DEFAULT TRUE,
    `last_seen_at` TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    `created_at` TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    `updated_at` TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    UNIQUE KEY `uq_device_token` (`token`),
    INDEX `idx_device_tokens_user_active` (`user_id`, `is_active`),
    INDEX `idx_device_tokens_updated` (`updated_at`),
    CONSTRAINT `fk_device_tokens_user` FOREIGN KEY (`user_id`)
        REFERENCES `users` (`id`) ON DELETE CASCADE ON UPDATE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;
