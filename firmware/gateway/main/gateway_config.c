#include "gateway_config.h"

#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#include "esp_console.h"
#include "esp_log.h"
#include "esp_mac.h"
#include "esp_system.h"
#include "freertos/FreeRTOS.h"
#include "freertos/semphr.h"
#include "nvs.h"
#include "sdkconfig.h"

static const char *TAG = "gw_cfg";

#define GW_CFG_NVS_NS "gw_cfg"

static gateway_config_t      s_cfg;
static SemaphoreHandle_t     s_cfg_mux = NULL;
static gateway_console_cbs_t s_cbs     = {0};

static void load_nvs_str(nvs_handle_t h, const char *key,
                         char *dst, size_t dst_size, const char *fallback)
{
    size_t len = dst_size;
    esp_err_t err = nvs_get_str(h, key, dst, &len);
    if (err == ESP_OK) {
        dst[dst_size - 1] = '\0';
        return;
    }
    if (err != ESP_ERR_NVS_NOT_FOUND) {
        ESP_LOGW(TAG, "Failed to read NVS key '%s': %s", key, esp_err_to_name(err));
    }
    if (fallback != NULL) {
        snprintf(dst, dst_size, "%s", fallback);
    } else {
        dst[0] = '\0';
    }
}

static esp_err_t save_nvs_str(const char *key, const char *val)
{
    nvs_handle_t h;
    esp_err_t err = nvs_open(GW_CFG_NVS_NS, NVS_READWRITE, &h);
    if (err != ESP_OK) {
        return err;
    }
    err = nvs_set_str(h, key, val);
    if (err == ESP_OK) {
        err = nvs_commit(h);
    }
    nvs_close(h);
    return err;
}

static esp_err_t save_nvs_u8(const char *key, uint8_t val)
{
    nvs_handle_t h;
    esp_err_t err = nvs_open(GW_CFG_NVS_NS, NVS_READWRITE, &h);
    if (err != ESP_OK) {
        return err;
    }
    err = nvs_set_u8(h, key, val);
    if (err == ESP_OK) {
        err = nvs_commit(h);
    }
    nvs_close(h);
    return err;
}

esp_err_t gateway_config_init(void)
{
    if (s_cfg_mux == NULL) {
        s_cfg_mux = xSemaphoreCreateMutex();
        if (s_cfg_mux == NULL) {
            return ESP_ERR_NO_MEM;
        }
    }

    memset(&s_cfg, 0, sizeof(s_cfg));

    nvs_handle_t h;
    esp_err_t err = nvs_open(GW_CFG_NVS_NS, NVS_READONLY, &h);
    if (err == ESP_OK) {
        load_nvs_str(h, "wifi_ssid", s_cfg.wifi_ssid, sizeof(s_cfg.wifi_ssid),
                     CONFIG_GATEWAY_WIFI_SSID);
        load_nvs_str(h, "wifi_pass", s_cfg.wifi_pass, sizeof(s_cfg.wifi_pass),
                     CONFIG_GATEWAY_WIFI_PASS);
        load_nvs_str(h, "server_url", s_cfg.server_url, sizeof(s_cfg.server_url),
                     CONFIG_GATEWAY_SERVER_URL);
        load_nvs_str(h, "gw_key", s_cfg.api_key, sizeof(s_cfg.api_key),
                     CONFIG_GATEWAY_API_KEY);

        uint8_t ch = (uint8_t)CONFIG_GATEWAY_WIFI_CHANNEL;
        if (nvs_get_u8(h, "wifi_ch", &ch) == ESP_OK && ch >= 1 && ch <= 14) {
            s_cfg.wifi_channel = ch;
        } else {
            s_cfg.wifi_channel = (uint8_t)CONFIG_GATEWAY_WIFI_CHANNEL;
        }

#ifdef CONFIG_GATEWAY_LOCK_REGISTRATION
        const uint8_t default_locked = 1;
#else
        const uint8_t default_locked = 0;
#endif
        uint8_t locked = default_locked;
        if (nvs_get_u8(h, "reg_locked", &locked) == ESP_OK) {
            s_cfg.reg_locked = (locked != 0);
        } else {
            s_cfg.reg_locked = (default_locked != 0);
        }
        nvs_close(h);
    } else {
        if (err != ESP_ERR_NVS_NOT_FOUND) {
            ESP_LOGW(TAG, "Cannot open NVS namespace '%s': %s",
                     GW_CFG_NVS_NS, esp_err_to_name(err));
        }
        snprintf(s_cfg.wifi_ssid, sizeof(s_cfg.wifi_ssid), "%s", CONFIG_GATEWAY_WIFI_SSID);
        snprintf(s_cfg.wifi_pass, sizeof(s_cfg.wifi_pass), "%s", CONFIG_GATEWAY_WIFI_PASS);
        snprintf(s_cfg.server_url, sizeof(s_cfg.server_url), "%s", CONFIG_GATEWAY_SERVER_URL);
        snprintf(s_cfg.api_key, sizeof(s_cfg.api_key), "%s", CONFIG_GATEWAY_API_KEY);
        s_cfg.wifi_channel = (uint8_t)CONFIG_GATEWAY_WIFI_CHANNEL;
#ifdef CONFIG_GATEWAY_LOCK_REGISTRATION
        s_cfg.reg_locked = true;
#else
        s_cfg.reg_locked = false;
#endif
    }

    return ESP_OK;
}

void gateway_config_get(gateway_config_t *out)
{
    if (out == NULL) {
        return;
    }
    if (s_cfg_mux != NULL) {
        xSemaphoreTake(s_cfg_mux, portMAX_DELAY);
    }
    *out = s_cfg;
    if (s_cfg_mux != NULL) {
        xSemaphoreGive(s_cfg_mux);
    }
}

bool gateway_config_is_reg_locked(void)
{
    bool locked;
    if (s_cfg_mux != NULL) {
        xSemaphoreTake(s_cfg_mux, portMAX_DELAY);
    }
    locked = s_cfg.reg_locked;
    if (s_cfg_mux != NULL) {
        xSemaphoreGive(s_cfg_mux);
    }
    return locked;
}

/* -------------------------------------------------------------------------- */
/* Serial provisioning commands                                               */
/* -------------------------------------------------------------------------- */

static int cmd_show_config(int argc, char **argv)
{
    (void)argc;
    (void)argv;

    gateway_config_t cfg;
    gateway_config_get(&cfg);

    uint8_t mac[6] = {0};
    esp_read_mac(mac, ESP_MAC_WIFI_STA);

    size_t key_len = strlen(cfg.api_key);
    char masked_key[24];
    if (key_len == 0) {
        snprintf(masked_key, sizeof(masked_key), "<unset>");
    } else if (key_len <= 8) {
        snprintf(masked_key, sizeof(masked_key), "**** (%u chars)", (unsigned)key_len);
    } else {
        snprintf(masked_key, sizeof(masked_key), "%.4s...%s",
                 cfg.api_key, cfg.api_key + key_len - 4);
    }

    printf("Gateway MAC : %02X:%02X:%02X:%02X:%02X:%02X\n",
           mac[0], mac[1], mac[2], mac[3], mac[4], mac[5]);
    printf("Wi-Fi SSID  : %s\n", cfg.wifi_ssid[0] ? cfg.wifi_ssid : "<unset>");
    printf("Wi-Fi Pass  : %s\n", cfg.wifi_pass[0] ? "<set>" : "<empty>");
    printf("Wi-Fi Chan  : %u\n", (unsigned)cfg.wifi_channel);
    printf("Server URL  : %s\n", cfg.server_url[0] ? cfg.server_url : "<unset>");
    printf("Gateway Key : %s\n", masked_key);
    printf("Reg Locked  : %s\n", cfg.reg_locked ? "yes (1)" : "no (0)");
    if (s_cbs.print_stats != NULL) {
        s_cbs.print_stats();
    }
    return 0;
}

static int cmd_set_wifi(int argc, char **argv)
{
    if (argc < 2 || argc > 3) {
        printf("Usage: set-wifi <ssid> [password]\n");
        return 1;
    }
    const char *ssid = argv[1];
    const char *pass = (argc == 3) ? argv[2] : "";

    if (strlen(ssid) == 0 || strlen(ssid) > GW_SSID_MAX_LEN) {
        printf("Error: SSID length must be 1..%d chars\n", GW_SSID_MAX_LEN);
        return 1;
    }
    if (strlen(pass) > GW_PASS_MAX_LEN) {
        printf("Error: password length must be <= %d chars\n", GW_PASS_MAX_LEN);
        return 1;
    }

    esp_err_t e1 = save_nvs_str("wifi_ssid", ssid);
    esp_err_t e2 = save_nvs_str("wifi_pass", pass);
    if (e1 != ESP_OK || e2 != ESP_OK) {
        printf("Error saving Wi-Fi config to NVS\n");
        return 1;
    }

    xSemaphoreTake(s_cfg_mux, portMAX_DELAY);
    snprintf(s_cfg.wifi_ssid, sizeof(s_cfg.wifi_ssid), "%s", ssid);
    snprintf(s_cfg.wifi_pass, sizeof(s_cfg.wifi_pass), "%s", pass);
    xSemaphoreGive(s_cfg_mux);

    printf("Wi-Fi credentials saved to NVS. Run 'reboot' to reconnect.\n");
    return 0;
}

static int cmd_set_server(int argc, char **argv)
{
    if (argc != 2) {
        printf("Usage: set-server <http://...|https://...>\n");
        return 1;
    }
    const char *url = argv[1];
    if (strncmp(url, "http://", 7) != 0 && strncmp(url, "https://", 8) != 0) {
        printf("Error: server URL must start with http:// or https://\n");
        return 1;
    }
    if (strlen(url) > GW_URL_MAX_LEN) {
        printf("Error: URL length must be <= %d chars\n", GW_URL_MAX_LEN);
        return 1;
    }

    if (save_nvs_str("server_url", url) != ESP_OK) {
        printf("Error saving server URL to NVS\n");
        return 1;
    }

    xSemaphoreTake(s_cfg_mux, portMAX_DELAY);
    snprintf(s_cfg.server_url, sizeof(s_cfg.server_url), "%s", url);
    xSemaphoreGive(s_cfg_mux);

    printf("Server URL saved to NVS. Run 'reboot' to apply.\n");
    return 0;
}

static int cmd_set_key(int argc, char **argv)
{
    if (argc != 2) {
        printf("Usage: set-key <X-Gateway-Key>\n");
        return 1;
    }
    const char *key = argv[1];
    size_t len = strlen(key);
    if (len == 0 || len > GW_KEY_MAX_LEN) {
        printf("Error: key length must be 1..%d chars\n", GW_KEY_MAX_LEN);
        return 1;
    }

    if (save_nvs_str("gw_key", key) != ESP_OK) {
        printf("Error saving gateway key to NVS\n");
        return 1;
    }

    xSemaphoreTake(s_cfg_mux, portMAX_DELAY);
    snprintf(s_cfg.api_key, sizeof(s_cfg.api_key), "%s", key);
    xSemaphoreGive(s_cfg_mux);

    printf("Gateway API key saved to NVS. Run 'reboot' to apply.\n");
    return 0;
}

static int cmd_set_channel(int argc, char **argv)
{
    if (argc != 2) {
        printf("Usage: set-channel <1..14>\n");
        return 1;
    }
    char *end = NULL;
    long ch = strtol(argv[1], &end, 10);
    if (end == argv[1] || *end != '\0' || ch < 1 || ch > 14) {
        printf("Error: channel must be an integer between 1 and 14\n");
        return 1;
    }

    if (save_nvs_u8("wifi_ch", (uint8_t)ch) != ESP_OK) {
        printf("Error saving channel to NVS\n");
        return 1;
    }

    xSemaphoreTake(s_cfg_mux, portMAX_DELAY);
    s_cfg.wifi_channel = (uint8_t)ch;
    xSemaphoreGive(s_cfg_mux);

    printf("Wi-Fi/ESP-NOW channel %ld saved to NVS. Run 'reboot' to apply.\n", ch);
    return 0;
}

static int cmd_reg_lock(int argc, char **argv)
{
    if (argc != 2 || (strcmp(argv[1], "0") != 0 && strcmp(argv[1], "1") != 0)) {
        printf("Usage: reg-lock <0|1>\n");
        return 1;
    }
    uint8_t locked = (argv[1][0] == '1') ? 1 : 0;
    if (save_nvs_u8("reg_locked", locked) != ESP_OK) {
        printf("Error saving reg_locked to NVS\n");
        return 1;
    }

    xSemaphoreTake(s_cfg_mux, portMAX_DELAY);
    s_cfg.reg_locked = (locked != 0);
    xSemaphoreGive(s_cfg_mux);

    printf("Node auto-registration is now %s.\n", locked ? "LOCKED" : "OPEN");
    return 0;
}

static int cmd_list_nodes(int argc, char **argv)
{
    (void)argc;
    (void)argv;
    if (s_cbs.list_nodes != NULL) {
        s_cbs.list_nodes();
    }
    return 0;
}

static int cmd_clear_nodes(int argc, char **argv)
{
    (void)argc;
    (void)argv;
    if (s_cbs.clear_nodes != NULL) {
        s_cbs.clear_nodes();
    }
    return 0;
}

static int cmd_reboot(int argc, char **argv)
{
    (void)argc;
    (void)argv;
    printf("Rebooting gateway...\n");
    fflush(stdout);
    vTaskDelay(pdMS_TO_TICKS(100));
    esp_restart();
    return 0;
}

static void register_cmd(const char *name, const char *help,
                         const char *hint, esp_console_cmd_func_t fn)
{
    esp_console_cmd_t c = {
        .command = name,
        .help = help,
        .hint = hint,
        .func = fn,
    };
    ESP_ERROR_CHECK(esp_console_cmd_register(&c));
}

esp_err_t gateway_config_start_console(const gateway_console_cbs_t *cbs)
{
    if (cbs != NULL) {
        s_cbs = *cbs;
    }

    esp_console_repl_t *repl = NULL;
    esp_console_repl_config_t repl_cfg = ESP_CONSOLE_REPL_CONFIG_DEFAULT();
    repl_cfg.prompt = "gw> ";
    repl_cfg.max_cmdline_length = 256;
    repl_cfg.task_stack_size = 4096;
    repl_cfg.task_priority = 2;

    esp_err_t err = esp_console_new_repl_stdio(&repl_cfg, &repl);
    if (err != ESP_OK) {
        ESP_LOGW(TAG, "Console REPL unavailable: %s", esp_err_to_name(err));
        return err;
    }

    esp_console_register_help_command();
    register_cmd("show-config", "Display gateway MAC, network config, and masked key", NULL, cmd_show_config);
    register_cmd("set-wifi", "Save Wi-Fi SSID and optional password to NVS", "<ssid> [password]", cmd_set_wifi);
    register_cmd("set-server", "Save ingest server URL to NVS", "<url>", cmd_set_server);
    register_cmd("set-key", "Save X-Gateway-Key secret to NVS", "<api_key>", cmd_set_key);
    register_cmd("set-channel", "Save ESP-NOW / Wi-Fi channel (1..14)", "<channel>", cmd_set_channel);
    register_cmd("reg-lock", "Lock (1) or unlock (0) new node auto-registration", "<0|1>", cmd_reg_lock);
    register_cmd("list-nodes", "List registered sensor nodes from NVS", NULL, cmd_list_nodes);
    register_cmd("clear-nodes", "Erase registered sensor node table in NVS", NULL, cmd_clear_nodes);
    register_cmd("reboot", "Restart the gateway ESP32", NULL, cmd_reboot);

    err = esp_console_start_repl(repl);
    if (err != ESP_OK) {
        ESP_LOGW(TAG, "Failed to start console REPL: %s", esp_err_to_name(err));
        return err;
    }
    return ESP_OK;
}
