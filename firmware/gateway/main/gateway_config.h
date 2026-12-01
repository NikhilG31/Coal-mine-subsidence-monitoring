#pragma once

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>
#include "esp_err.h"

#ifdef __cplusplus
extern "C" {
#endif

#define GW_SSID_MAX_LEN       32
#define GW_PASS_MAX_LEN       64
#define GW_URL_MAX_LEN        192
#define GW_KEY_MAX_LEN        96

typedef struct {
    char    wifi_ssid[GW_SSID_MAX_LEN + 1];
    char    wifi_pass[GW_PASS_MAX_LEN + 1];
    char    server_url[GW_URL_MAX_LEN + 1];
    char    api_key[GW_KEY_MAX_LEN + 1];
    uint8_t wifi_channel;
    bool    reg_locked;
} gateway_config_t;

typedef struct {
    void (*list_nodes)(void);
    void (*clear_nodes)(void);
    void (*print_stats)(void);
} gateway_console_cbs_t;

/**
 * @brief Initialize NVS configuration store and load gateway settings.
 *        Reads NVS namespace "gw_cfg" and falls back to Kconfig defaults.
 */
esp_err_t gateway_config_init(void);

/**
 * @brief Thread-safe snapshot copy of active gateway configuration.
 */
void gateway_config_get(gateway_config_t *out);

/**
 * @brief Thread-safe check of whether unknown node auto-registration is locked.
 */
bool gateway_config_is_reg_locked(void);

/**
 * @brief Start the interactive USB/UART serial provisioning console REPL.
 */
esp_err_t gateway_config_start_console(const gateway_console_cbs_t *cbs);

#ifdef __cplusplus
}
#endif
