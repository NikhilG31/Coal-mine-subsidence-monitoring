#include <ctype.h>
#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <strings.h>

#include "esp_crt_bundle.h"
#include "esp_event.h"
#include "esp_http_client.h"
#include "esp_log.h"
#include "esp_mac.h"
#include "esp_netif.h"
#include "esp_now.h"
#include "esp_system.h"
#include "esp_task_wdt.h"
#include "esp_wifi.h"
#include "nvs.h"
#include "nvs_flash.h"

#include "freertos/FreeRTOS.h"
#include "freertos/queue.h"
#include "freertos/semphr.h"
#include "freertos/task.h"

#include "gateway_config.h"
#include "sdkconfig.h"

static const char *TAG = "espnow_gateway";

#define MAX_NODES               CONFIG_GATEWAY_MAX_NODES
#define RING_BUF_CAP            CONFIG_GATEWAY_RING_BUF_CAP
#define RX_QUEUE_LENGTH         24
#define SOS_QUEUE_LENGTH        16
#define NVS_NAMESPACE           "node_reg"
#define NVS_REGISTRY_KEY        "registry"

/*
 * A node sends each SOS press several times (burst + backup in the next
 * regular packet). Repeats from the same node within this window are treated
 * as the same incident and are not flagged to the server again.
 */
#define SOS_DEDUPE_MS           10000
#define LOCAL_SIREN_COOLDOWN_MS 30000
#define SERVER_TIMEOUT_MS       4000
#define TWDT_TIMEOUT_MS         15000
#define DEFAULT_RETRY_AFTER_MS  1500

/*
 * ESP-NOW input format (37 bytes).
 * Must match the sensor node's transmitted structure exactly.
 */
typedef struct __attribute__((packed)) {
    uint8_t  mac_address[6];
    uint32_t counter;
    float    tiltX;
    float    tiltY;
    float    vibration_magnitude;
    bool     vibration_detected;
    float    battery_voltage;
    float    battery_percentage;
    bool     sos_active;
    uint8_t  danger_level;
    bool     fast_mode;
    bool     buzzer_on;
    uint16_t last_cmd_seq;
} espnow_rx_payload_t;

#define RX_PAYLOAD_LEGACY_SIZE     offsetof(espnow_rx_payload_t, sos_active)
#define RX_PAYLOAD_NO_STATUS_SIZE  offsetof(espnow_rx_payload_t, danger_level)

/*
 * Gateway-to-server dataset (38 bytes, frozen wire format).
 */
typedef struct __attribute__((packed)) {
    uint8_t  gateway_mac_address[6];
    uint8_t  node_id;
    uint32_t counter;
    float    tiltX;
    float    tiltY;
    float    vibration_magnitude;
    bool     vibration_detected;
    float    battery_voltage;
    float    battery_percentage;
    bool     sos_active;
    uint8_t  danger_level;
    bool     fast_mode;
    bool     buzzer_on;
    uint16_t last_cmd_seq;
} payload_t;

_Static_assert(sizeof(payload_t) == 38, "payload_t must be 38 bytes");

/* Gateway -> node command (10 bytes). Must match the sensor node's command_t. */
#define CMD_MAGIC  0xA5

enum {
    CMD_BUZZER_ON     = 1,
    CMD_BUZZER_OFF    = 2,
    CMD_RESUME_NORMAL = 3,
};

typedef struct __attribute__((packed)) {
    uint8_t  magic;          /* CMD_MAGIC */
    uint8_t  cmd;
    uint8_t  target_mac[6];  /* node MAC */
    uint16_t seq;            /* server 1..65535; 0 reserved for local emergency buzzer */
} command_t;

_Static_assert(sizeof(command_t) == 10, "command_t must be 10 bytes");

#define CMD_SEND_GAP_MS      20
#define SERVER_RESP_BUF_SIZE 512

typedef struct {
    uint8_t mac[6];
    uint8_t node_id;
    bool active;
} registered_node_t;

/* Stored in NVS so node IDs remain the same after a gateway reboot. */
typedef struct {
    uint16_t next_node_id;
    registered_node_t nodes[MAX_NODES];
} node_registry_t;

typedef struct {
    uint8_t source_mac[6];
    espnow_rx_payload_t data;
} received_packet_t;

typedef enum {
    POST_OK = 0,
    POST_RETRYABLE,
    POST_REJECTED,
    POST_AUTH_ERROR,
} post_result_t;

/* -------------------------------------------------------------------------- */
/* Shared state                                                               */
/* -------------------------------------------------------------------------- */

static node_registry_t   node_registry;
static nvs_handle_t      registry_nvs;
static SemaphoreHandle_t registry_mux = NULL;

static QueueHandle_t     rx_queue  = NULL;
static QueueHandle_t     sos_queue = NULL;

/* Store-and-forward ring buffer for non-SOS telemetry while offline. */
static payload_t         ring_buf[RING_BUF_CAP];
static size_t            ring_head  = 0;
static size_t            ring_tail  = 0;
static size_t            ring_count = 0;
static uint32_t          ring_overwrites = 0;
static SemaphoreHandle_t ring_mux = NULL;

/* Per-node SOS dedupe and in-flight tracking, indexed by node ID (1-255). */
static TickType_t        last_sos_tick[256];
static bool              sos_seen[256];
static bool              sos_pending[256];
static SemaphoreHandle_t sos_state_mux = NULL;

static TickType_t        last_local_siren_tick = 0;
static bool              local_siren_sent_once = false;

static volatile bool     wifi_connected = false;
static uint8_t           configured_channel = CONFIG_GATEWAY_WIFI_CHANNEL;

/* -------------------------------------------------------------------------- */
/* Watchdog helper                                                            */
/* -------------------------------------------------------------------------- */

static void twdt_init_and_subscribe_current(void)
{
    esp_task_wdt_config_t cfg = {
        .timeout_ms = TWDT_TIMEOUT_MS,
        .idle_core_mask = (1U << portNUM_PROCESSORS) - 1U,
        .trigger_panic = true,
    };
    esp_err_t err = esp_task_wdt_reconfigure(&cfg);
    if (err == ESP_ERR_INVALID_STATE) {
        err = esp_task_wdt_init(&cfg);
    }
    if (err != ESP_OK) {
        ESP_LOGW(TAG, "TWDT config failed: %s", esp_err_to_name(err));
    }
    err = esp_task_wdt_add(NULL);
    if (err != ESP_OK && err != ESP_ERR_INVALID_ARG) {
        ESP_LOGW(TAG, "TWDT subscribe failed: %s", esp_err_to_name(err));
    }
}

static void delay_ms_feeding_wdt(uint32_t total_ms)
{
    uint32_t elapsed = 0;
    while (elapsed < total_ms) {
        uint32_t step = total_ms - elapsed;
        if (step > 500) {
            step = 500;
        }
        vTaskDelay(pdMS_TO_TICKS(step));
        esp_task_wdt_reset();
        elapsed += step;
    }
}

/* -------------------------------------------------------------------------- */
/* Wi-Fi event handler                                                        */
/* -------------------------------------------------------------------------- */

static void wifi_event_handler(void *arg, esp_event_base_t base,
                               int32_t id, void *data)
{
    (void)arg;
    if (base == WIFI_EVENT && id == WIFI_EVENT_STA_DISCONNECTED) {
        wifi_connected = false;
        ESP_LOGW(TAG, "Wi-Fi disconnected; reconnecting");
        esp_wifi_connect();
    } else if (base == IP_EVENT && id == IP_EVENT_STA_GOT_IP) {
        ip_event_got_ip_t *ev = (ip_event_got_ip_t *)data;
        wifi_connected = true;
        ESP_LOGI(TAG, "Wi-Fi connected. IP: " IPSTR, IP2STR(&ev->ip_info.ip));

        uint8_t ch = 0;
        wifi_second_chan_t second = WIFI_SECOND_CHAN_NONE;
        if (esp_wifi_get_channel(&ch, &second) == ESP_OK && ch != configured_channel) {
            ESP_LOGW(TAG, "Router is on channel %u but configured ESP-NOW channel is %u: "
                     "ESP-NOW packets will be missed unless channels match",
                     (unsigned)ch, (unsigned)configured_channel);
        }
    }
}

/* -------------------------------------------------------------------------- */
/* Ring buffer (store-and-forward)                                            */
/* -------------------------------------------------------------------------- */

static void ring_push(const payload_t *pkt)
{
    xSemaphoreTake(ring_mux, portMAX_DELAY);
    if (ring_count == RING_BUF_CAP) {
        ring_head = (ring_head + 1) % RING_BUF_CAP;
        ring_count--;
        ring_overwrites++;
    }
    ring_buf[ring_tail] = *pkt;
    ring_tail = (ring_tail + 1) % RING_BUF_CAP;
    ring_count++;
    xSemaphoreGive(ring_mux);
}

static bool ring_peek(payload_t *out)
{
    bool ok = false;
    xSemaphoreTake(ring_mux, portMAX_DELAY);
    if (ring_count > 0) {
        *out = ring_buf[ring_head];
        ok = true;
    }
    xSemaphoreGive(ring_mux);
    return ok;
}

static void ring_pop(void)
{
    xSemaphoreTake(ring_mux, portMAX_DELAY);
    if (ring_count > 0) {
        ring_head = (ring_head + 1) % RING_BUF_CAP;
        ring_count--;
    }
    xSemaphoreGive(ring_mux);
}

/* -------------------------------------------------------------------------- */
/* Node registry                                                              */
/* -------------------------------------------------------------------------- */

static void load_node_registry(void)
{
    size_t required_size = sizeof(node_registry);
    esp_err_t err = nvs_get_blob(registry_nvs, NVS_REGISTRY_KEY,
                                 &node_registry, &required_size);

    if (err == ESP_OK && required_size == sizeof(node_registry)) {
        if (node_registry.next_node_id == 0 ||
            node_registry.next_node_id > 256) {
            node_registry.next_node_id = 1;
        }

        ESP_LOGI(TAG, "Loaded node registry from NVS. Next node ID: %u",
                 (unsigned int)node_registry.next_node_id);

        for (int i = 0; i < MAX_NODES; i++) {
            if (node_registry.nodes[i].active) {
                const uint8_t *m = node_registry.nodes[i].mac;
                ESP_LOGI(TAG, "Registered NODE %u: %02X:%02X:%02X:%02X:%02X:%02X",
                         node_registry.nodes[i].node_id,
                         m[0], m[1], m[2], m[3], m[4], m[5]);
            }
        }
    } else {
        memset(&node_registry, 0, sizeof(node_registry));
        node_registry.next_node_id = 1;

        if (err != ESP_ERR_NVS_NOT_FOUND) {
            ESP_LOGW(TAG, "Node registry reset (%s; MAX_NODES=%d)",
                     esp_err_to_name(err), MAX_NODES);
        } else {
            ESP_LOGI(TAG, "No saved node registry. Starting a new registry (max %d nodes).",
                     MAX_NODES);
        }

        ESP_ERROR_CHECK(nvs_set_blob(registry_nvs, NVS_REGISTRY_KEY,
                                     &node_registry, sizeof(node_registry)));
        ESP_ERROR_CHECK(nvs_commit(registry_nvs));
    }
}

static int get_or_register_node(const uint8_t *mac)
{
    xSemaphoreTake(registry_mux, portMAX_DELAY);

    for (int i = 0; i < MAX_NODES; i++) {
        if (node_registry.nodes[i].active &&
            memcmp(node_registry.nodes[i].mac, mac, 6) == 0) {
            int nid = node_registry.nodes[i].node_id;
            xSemaphoreGive(registry_mux);
            return nid;
        }
    }

    if (gateway_config_is_reg_locked()) {
        xSemaphoreGive(registry_mux);
        ESP_LOGW(TAG, "Ignoring unregistered MAC %02X:%02X:%02X:%02X:%02X:%02X (reg-lock enabled)",
                 mac[0], mac[1], mac[2], mac[3], mac[4], mac[5]);
        return -1;
    }

    for (int i = 0; i < MAX_NODES; i++) {
        if (!node_registry.nodes[i].active) {
            if (node_registry.next_node_id > 255) {
                xSemaphoreGive(registry_mux);
                ESP_LOGE(TAG, "Node ID range exhausted (uint8_t supports 1-255)");
                return -1;
            }

            registered_node_t *node = &node_registry.nodes[i];
            memcpy(node->mac, mac, 6);
            node->node_id = (uint8_t)node_registry.next_node_id++;
            node->active = true;

            esp_err_t err = nvs_set_blob(registry_nvs, NVS_REGISTRY_KEY,
                                         &node_registry, sizeof(node_registry));
            if (err == ESP_OK) {
                err = nvs_commit(registry_nvs);
            }

            if (err != ESP_OK) {
                ESP_LOGE(TAG, "Could not save node registry: %s",
                         esp_err_to_name(err));
                node->active = false;
                node_registry.next_node_id--;
                xSemaphoreGive(registry_mux);
                return -1;
            }

            uint8_t assigned = node->node_id;
            xSemaphoreGive(registry_mux);

            ESP_LOGI(TAG,
                     "NEW NODE: assigned NODE %u to MAC %02X:%02X:%02X:%02X:%02X:%02X",
                     assigned, mac[0], mac[1], mac[2], mac[3], mac[4], mac[5]);
            return assigned;
        }
    }

    xSemaphoreGive(registry_mux);
    ESP_LOGE(TAG, "Node table full. Maximum supported nodes: %d", MAX_NODES);
    return -1;
}

static void console_list_nodes(void)
{
    xSemaphoreTake(registry_mux, portMAX_DELAY);
    int count = 0;
    for (int i = 0; i < MAX_NODES; i++) {
        if (node_registry.nodes[i].active) {
            const uint8_t *m = node_registry.nodes[i].mac;
            printf("  NODE %-3u -> %02X:%02X:%02X:%02X:%02X:%02X\n",
                   node_registry.nodes[i].node_id,
                   m[0], m[1], m[2], m[3], m[4], m[5]);
            count++;
        }
    }
    printf("Total registered nodes: %d / %d (next ID: %u)\n",
           count, MAX_NODES, (unsigned)node_registry.next_node_id);
    xSemaphoreGive(registry_mux);
}

static void console_clear_nodes(void)
{
    xSemaphoreTake(registry_mux, portMAX_DELAY);
    memset(&node_registry, 0, sizeof(node_registry));
    node_registry.next_node_id = 1;
    esp_err_t err = nvs_set_blob(registry_nvs, NVS_REGISTRY_KEY,
                                 &node_registry, sizeof(node_registry));
    if (err == ESP_OK) {
        err = nvs_commit(registry_nvs);
    }
    xSemaphoreGive(registry_mux);

    if (err == ESP_OK) {
        printf("Cleared node registry in NVS.\n");
    } else {
        printf("Failed to clear node registry: %s\n", esp_err_to_name(err));
    }
}

static void console_print_stats(void)
{
    xSemaphoreTake(ring_mux, portMAX_DELAY);
    size_t buffered = ring_count;
    uint32_t overwrites = ring_overwrites;
    xSemaphoreGive(ring_mux);

    UBaseType_t sos_queued = (sos_queue != NULL) ? uxQueueMessagesWaiting(sos_queue) : 0;
    printf("Wi-Fi Link  : %s\n", wifi_connected ? "connected" : "disconnected");
    printf("Ring Buffer : %u / %d packets (overwrites: %lu)\n",
           (unsigned)buffered, RING_BUF_CAP, (unsigned long)overwrites);
    printf("SOS Queue   : %u / %d pending\n",
           (unsigned)sos_queued, SOS_QUEUE_LENGTH);
}

/* -------------------------------------------------------------------------- */
/* ESP-NOW receive callback                                                   */
/* -------------------------------------------------------------------------- */

static void on_recv(const esp_now_recv_info_t *info,
                    const uint8_t *data,
                    int len)
{
    if (info == NULL || info->src_addr == NULL || data == NULL) {
        return;
    }

    if (len < 0 ||
        ((size_t)len != sizeof(espnow_rx_payload_t) &&
         (size_t)len != RX_PAYLOAD_NO_STATUS_SIZE &&
         (size_t)len != RX_PAYLOAD_LEGACY_SIZE)) {
        ESP_LOGW(TAG, "Invalid packet size: received %d bytes, expected %u (or older %u / %u)",
                 len, (unsigned int)sizeof(espnow_rx_payload_t),
                 (unsigned int)RX_PAYLOAD_NO_STATUS_SIZE,
                 (unsigned int)RX_PAYLOAD_LEGACY_SIZE);
        return;
    }

    received_packet_t packet;
    memset(&packet, 0, sizeof(packet));
    memcpy(packet.source_mac, info->src_addr, 6);
    memcpy(&packet.data, data, (size_t)len);

    if (memcmp(packet.source_mac, packet.data.mac_address, 6) != 0) {
        ESP_LOGW(TAG, "Source MAC does not match payload MAC; packet ignored");
        return;
    }

    if (xQueueSend(rx_queue, &packet, 0) != pdTRUE) {
        ESP_LOGW(TAG, "RX queue full; packet dropped");
    }
}

/* -------------------------------------------------------------------------- */
/* Gateway -> node commands                                                   */
/* -------------------------------------------------------------------------- */

static char     server_resp[SERVER_RESP_BUF_SIZE];
static size_t   server_resp_len = 0;
static uint32_t server_retry_after_ms = DEFAULT_RETRY_AFTER_MS;

static esp_err_t http_event_handler(esp_http_client_event_t *evt)
{
    if (evt->event_id == HTTP_EVENT_ON_HEADER &&
        evt->header_key != NULL && evt->header_value != NULL) {
        if (strcasecmp(evt->header_key, "Retry-After") == 0) {
            char *end = NULL;
            long secs = strtol(evt->header_value, &end, 10);
            if (end != evt->header_value && secs >= 1 && secs <= 30) {
                server_retry_after_ms = (uint32_t)secs * 1000U;
            }
        }
    } else if (evt->event_id == HTTP_EVENT_ON_DATA &&
               evt->data != NULL && evt->data_len > 0) {
        size_t room = sizeof(server_resp) - 1 - server_resp_len;
        size_t n = ((size_t)evt->data_len < room) ? (size_t)evt->data_len : room;

        memcpy(server_resp + server_resp_len, evt->data, n);
        server_resp_len += n;
        server_resp[server_resp_len] = '\0';
    }
    return ESP_OK;
}

static void on_cmd_sent(const esp_now_send_info_t *tx_info, esp_now_send_status_t status)
{
    (void)tx_info;
    if (status != ESP_NOW_SEND_SUCCESS) {
        ESP_LOGW(TAG, "Command delivery failed (no ACK from node)");
    }
}

static void send_command_to_mac(const uint8_t *mac, uint8_t node_id,
                                uint8_t cmd, uint16_t seq)
{
    if (!esp_now_is_peer_exist(mac)) {
        esp_now_peer_info_t peer = {0};

        memcpy(peer.peer_addr, mac, 6);
        peer.channel = 0;
        peer.ifidx = WIFI_IF_STA;
        peer.encrypt = false;

        esp_err_t add_err = esp_now_add_peer(&peer);
        if (add_err != ESP_OK) {
            ESP_LOGE(TAG, "Cannot add node %u as peer: %s",
                     node_id, esp_err_to_name(add_err));
            return;
        }
    }

    command_t c = { .magic = CMD_MAGIC, .cmd = cmd, .seq = seq };
    memcpy(c.target_mac, mac, 6);

    esp_err_t err = esp_now_send(mac, (const uint8_t *)&c, sizeof(c));
    if (err == ESP_OK) {
        ESP_LOGW(TAG, "Command %u (seq %u) sent to node %u",
                 (unsigned)cmd, (unsigned)seq, node_id);
    } else {
        ESP_LOGE(TAG, "Command to node %u failed: %s",
                 node_id, esp_err_to_name(err));
    }
}

static void broadcast_local_emergency_buzzer(void)
{
#ifdef CONFIG_GATEWAY_LOCAL_SIREN_ON_CRIT
    TickType_t now = xTaskGetTickCount();
    if (local_siren_sent_once &&
        (now - last_local_siren_tick) < pdMS_TO_TICKS(LOCAL_SIREN_COOLDOWN_MS)) {
        return;
    }
    local_siren_sent_once = true;
    last_local_siren_tick = now;

    registered_node_t snapshot[MAX_NODES];
    xSemaphoreTake(registry_mux, portMAX_DELAY);
    memcpy(snapshot, node_registry.nodes, sizeof(snapshot));
    xSemaphoreGive(registry_mux);

    ESP_LOGW(TAG, "Local emergency safeguard: activating node buzzers (seq 0)");
    for (int i = 0; i < MAX_NODES; i++) {
        if (snapshot[i].active) {
            send_command_to_mac(snapshot[i].mac, snapshot[i].node_id,
                                CMD_BUZZER_ON, 0);
            vTaskDelay(pdMS_TO_TICKS(CMD_SEND_GAP_MS));
        }
    }
#endif
}

static void handle_server_commands(char *body)
{
    char *save = NULL;

    for (char *line = strtok_r(body, "\r\n", &save);
         line != NULL;
         line = strtok_r(NULL, "\r\n", &save)) {
        char target[8];
        char name[16];
        unsigned int seq = 0;

        if (sscanf(line, "CMD,%7[^,],%15[^,],%u", target, name, &seq) != 3 ||
            seq == 0 || seq > 0xFFFF) {
            ESP_LOGW(TAG, "Ignoring malformed server command: %s", line);
            continue;
        }

        uint8_t cmd;
        if (strcmp(name, "BUZZER_ON") == 0) {
            cmd = CMD_BUZZER_ON;
        } else if (strcmp(name, "BUZZER_OFF") == 0) {
            cmd = CMD_BUZZER_OFF;
        } else if (strcmp(name, "RESUME") == 0) {
            cmd = CMD_RESUME_NORMAL;
        } else {
            ESP_LOGW(TAG, "Unknown server command name: %s", name);
            continue;
        }

        registered_node_t snapshot[MAX_NODES];
        xSemaphoreTake(registry_mux, portMAX_DELAY);
        memcpy(snapshot, node_registry.nodes, sizeof(snapshot));
        xSemaphoreGive(registry_mux);

        if (strcmp(target, "ALL") == 0) {
            for (int i = 0; i < MAX_NODES; i++) {
                if (snapshot[i].active) {
                    send_command_to_mac(snapshot[i].mac, snapshot[i].node_id,
                                        cmd, (uint16_t)seq);
                    vTaskDelay(pdMS_TO_TICKS(CMD_SEND_GAP_MS));
                }
            }
        } else {
            char *end = NULL;
            unsigned long id = strtoul(target, &end, 10);
            const registered_node_t *found = NULL;

            if (end != target && *end == '\0') {
                for (int i = 0; i < MAX_NODES; i++) {
                    if (snapshot[i].active && snapshot[i].node_id == id) {
                        found = &snapshot[i];
                        break;
                    }
                }
            }
            if (found != NULL) {
                send_command_to_mac(found->mac, found->node_id, cmd, (uint16_t)seq);
                vTaskDelay(pdMS_TO_TICKS(CMD_SEND_GAP_MS));
            } else {
                ESP_LOGW(TAG, "Server command for unknown node '%s'", target);
            }
        }
    }
}

/* -------------------------------------------------------------------------- */
/* HTTP / HTTPS uplink                                                        */
/* -------------------------------------------------------------------------- */

static post_result_t publish_to_server(const payload_t *out, uint32_t *retry_ms_out)
{
    if (retry_ms_out != NULL) {
        *retry_ms_out = DEFAULT_RETRY_AFTER_MS;
    }

    if (!wifi_connected) {
        return POST_RETRYABLE;
    }

    gateway_config_t cfg;
    gateway_config_get(&cfg);

    if (cfg.server_url[0] == '\0' || cfg.api_key[0] == '\0') {
        static TickType_t last_cfg_warn = 0;
        static bool warned_once = false;
        TickType_t now = xTaskGetTickCount();
        if (!warned_once || (now - last_cfg_warn) >= pdMS_TO_TICKS(30000)) {
            warned_once = true;
            last_cfg_warn = now;
            ESP_LOGW(TAG, "Server URL or X-Gateway-Key unset; buffering packets. "
                     "Use serial console: set-server <url> and set-key <key>");
        }
        return POST_RETRYABLE;
    }

    static esp_http_client_handle_t client = NULL;
    static char active_url[GW_URL_MAX_LEN + 1] = {0};
    static char active_key[GW_KEY_MAX_LEN + 1] = {0};

    if (client != NULL &&
        (strcmp(active_url, cfg.server_url) != 0 ||
         strcmp(active_key, cfg.api_key) != 0)) {
        esp_http_client_cleanup(client);
        client = NULL;
    }

    if (client == NULL) {
        bool is_https = (strncmp(cfg.server_url, "https://", 8) == 0);
        esp_http_client_config_t http_cfg = {
            .url = cfg.server_url,
            .method = HTTP_METHOD_POST,
            .timeout_ms = SERVER_TIMEOUT_MS,
            .keep_alive_enable = true,
            .event_handler = http_event_handler,
            .crt_bundle_attach = is_https ? esp_crt_bundle_attach : NULL,
        };
        client = esp_http_client_init(&http_cfg);
        if (client == NULL) {
            ESP_LOGE(TAG, "HTTP client init failed");
            return POST_RETRYABLE;
        }
        esp_http_client_set_header(client, "Content-Type", "application/octet-stream");
        esp_http_client_set_header(client, "X-Gateway-Key", cfg.api_key);
        snprintf(active_url, sizeof(active_url), "%s", cfg.server_url);
        snprintf(active_key, sizeof(active_key), "%s", cfg.api_key);
    }

    esp_http_client_set_post_field(client, (const char *)out, sizeof(payload_t));
    server_resp_len = 0;
    server_resp[0] = '\0';
    server_retry_after_ms = DEFAULT_RETRY_AFTER_MS;

    esp_err_t err = esp_http_client_perform(client);
    if (err != ESP_OK) {
        ESP_LOGW(TAG, "Server POST failed: %s", esp_err_to_name(err));
        return POST_RETRYABLE;
    }

    int status = esp_http_client_get_status_code(client);
    if (status == 200) {
        if (server_resp_len > 0) {
            handle_server_commands(server_resp);
        }
        return POST_OK;
    }

    if (status == 401 || status == 403) {
        ESP_LOGE(TAG, "Server rejected X-Gateway-Key (HTTP %d); check gateway key in NVS",
                 status);
        if (retry_ms_out != NULL) {
            *retry_ms_out = 5000;
        }
        return POST_AUTH_ERROR;
    }

    if (status == 400) {
        ESP_LOGE(TAG, "Server rejected malformed 38-byte payload (HTTP 400); dropping");
        return POST_REJECTED;
    }

    ESP_LOGW(TAG, "Server replied HTTP %d (retry_after=%lu ms)",
             status, (unsigned long)server_retry_after_ms);
    if (retry_ms_out != NULL) {
        *retry_ms_out = server_retry_after_ms;
    }
    return POST_RETRYABLE;
}

static void uplink_task(void *arg)
{
    (void)arg;
    twdt_init_and_subscribe_current();

    payload_t pkt;

    while (1) {
        esp_task_wdt_reset();

        /* Priority 1: Always drain SOS queue before normal telemetry. */
        if (xQueueReceive(sos_queue, &pkt, pdMS_TO_TICKS(200)) == pdTRUE) {
            const uint8_t nid = pkt.node_id;

            while (1) {
                esp_task_wdt_reset();

                if (!wifi_connected) {
                    delay_ms_feeding_wdt(1000);
                    continue;
                }

                uint32_t retry_ms = DEFAULT_RETRY_AFTER_MS;
                post_result_t res = publish_to_server(&pkt, &retry_ms);

                if (res == POST_OK) {
                    xSemaphoreTake(sos_state_mux, portMAX_DELAY);
                    sos_seen[nid] = true;
                    last_sos_tick[nid] = xTaskGetTickCount();
                    sos_pending[nid] = false;
                    xSemaphoreGive(sos_state_mux);
                    ESP_LOGW(TAG, "SOS delivered for NODE %u", nid);
                    break;
                }

                if (res == POST_REJECTED) {
                    xSemaphoreTake(sos_state_mux, portMAX_DELAY);
                    sos_pending[nid] = false;
                    xSemaphoreGive(sos_state_mux);
                    break;
                }

                ESP_LOGW(TAG, "Retrying SOS for NODE %u in %lu ms",
                         nid, (unsigned long)retry_ms);
                delay_ms_feeding_wdt(retry_ms);
            }
            continue;
        }

        /* Priority 2: Drain store-and-forward ring buffer when Wi-Fi is ready. */
        if (wifi_connected && ring_peek(&pkt)) {
            uint32_t retry_ms = DEFAULT_RETRY_AFTER_MS;
            post_result_t res = publish_to_server(&pkt, &retry_ms);

            if (res == POST_OK || res == POST_REJECTED) {
                ring_pop();
            } else {
                delay_ms_feeding_wdt(retry_ms);
            }
            continue;
        }

        delay_ms_feeding_wdt(100);
    }
}

/* -------------------------------------------------------------------------- */
/* Application                                                                */
/* -------------------------------------------------------------------------- */

void app_main(void)
{
    esp_err_t ret = nvs_flash_init();
    if (ret == ESP_ERR_NVS_NO_FREE_PAGES ||
        ret == ESP_ERR_NVS_NEW_VERSION_FOUND) {
        ESP_ERROR_CHECK(nvs_flash_erase());
        ret = nvs_flash_init();
    }
    ESP_ERROR_CHECK(ret);

    ESP_ERROR_CHECK(gateway_config_init());

    gateway_config_t gw_cfg;
    gateway_config_get(&gw_cfg);
    configured_channel = gw_cfg.wifi_channel;

    registry_mux  = xSemaphoreCreateMutex();
    ring_mux      = xSemaphoreCreateMutex();
    sos_state_mux = xSemaphoreCreateMutex();
    rx_queue      = xQueueCreate(RX_QUEUE_LENGTH, sizeof(received_packet_t));
    sos_queue     = xQueueCreate(SOS_QUEUE_LENGTH, sizeof(payload_t));

    if (registry_mux == NULL || ring_mux == NULL || sos_state_mux == NULL ||
        rx_queue == NULL || sos_queue == NULL) {
        ESP_LOGE(TAG, "Failed to allocate RTOS primitives");
        return;
    }

    ESP_ERROR_CHECK(nvs_open(NVS_NAMESPACE, NVS_READWRITE, &registry_nvs));
    load_node_registry();

    ESP_ERROR_CHECK(esp_netif_init());
    ESP_ERROR_CHECK(esp_event_loop_create_default());
    esp_netif_create_default_wifi_sta();

    ESP_ERROR_CHECK(esp_event_handler_register(WIFI_EVENT, WIFI_EVENT_STA_DISCONNECTED,
                                               wifi_event_handler, NULL));
    ESP_ERROR_CHECK(esp_event_handler_register(IP_EVENT, IP_EVENT_STA_GOT_IP,
                                               wifi_event_handler, NULL));

    wifi_init_config_t wifi_cfg = WIFI_INIT_CONFIG_DEFAULT();
    ESP_ERROR_CHECK(esp_wifi_init(&wifi_cfg));
    ESP_ERROR_CHECK(esp_wifi_set_mode(WIFI_MODE_STA));

    if (gw_cfg.wifi_ssid[0] != '\0') {
        wifi_config_t sta_cfg = {0};
        memcpy(sta_cfg.sta.ssid, gw_cfg.wifi_ssid,
               strnlen(gw_cfg.wifi_ssid, sizeof(sta_cfg.sta.ssid)));
        memcpy(sta_cfg.sta.password, gw_cfg.wifi_pass,
               strnlen(gw_cfg.wifi_pass, sizeof(sta_cfg.sta.password)));
        ESP_ERROR_CHECK(esp_wifi_set_config(WIFI_IF_STA, &sta_cfg));
    } else {
        ESP_LOGW(TAG, "Wi-Fi SSID is unset; configure via console: set-wifi <ssid> [password]");
    }

    ESP_ERROR_CHECK(esp_wifi_start());
    ESP_ERROR_CHECK(esp_wifi_set_channel(configured_channel, WIFI_SECOND_CHAN_NONE));
    ESP_ERROR_CHECK(esp_wifi_set_ps(WIFI_PS_NONE));
    if (gw_cfg.wifi_ssid[0] != '\0') {
        ESP_ERROR_CHECK(esp_wifi_connect());
    }

    uint8_t gateway_mac[6] = {0};
    ESP_ERROR_CHECK(esp_read_mac(gateway_mac, ESP_MAC_WIFI_STA));

    ESP_LOGI(TAG, "Gateway MAC: %02X:%02X:%02X:%02X:%02X:%02X",
             gateway_mac[0], gateway_mac[1], gateway_mac[2],
             gateway_mac[3], gateway_mac[4], gateway_mac[5]);

    ESP_ERROR_CHECK(esp_now_init());
    ESP_ERROR_CHECK(esp_now_register_recv_cb(on_recv));
    ESP_ERROR_CHECK(esp_now_register_send_cb(on_cmd_sent));

    gateway_console_cbs_t console_cbs = {
        .list_nodes  = console_list_nodes,
        .clear_nodes = console_clear_nodes,
        .print_stats = console_print_stats,
    };
    gateway_config_start_console(&console_cbs);

    twdt_init_and_subscribe_current();

    if (xTaskCreate(uplink_task, "uplink_task", 8192, NULL,
                    tskIDLE_PRIORITY + 3, NULL) != pdPASS) {
        ESP_LOGE(TAG, "Failed to create uplink_task");
        return;
    }

    ESP_LOGI(TAG, "ESP-NOW gateway ready on channel %u (max %d nodes, ring buffer %d).",
             (unsigned)configured_channel, MAX_NODES, RING_BUF_CAP);

    received_packet_t received;

    while (1) {
        esp_task_wdt_reset();

        if (xQueueReceive(rx_queue, &received, pdMS_TO_TICKS(1000)) != pdTRUE) {
            continue;
        }

        int assigned_node = get_or_register_node(received.source_mac);
        if (assigned_node < 0) {
            continue;
        }

        payload_t server_data = {
            .gateway_mac_address = {
                gateway_mac[0], gateway_mac[1], gateway_mac[2],
                gateway_mac[3], gateway_mac[4], gateway_mac[5]
            },
            .node_id = (uint8_t)assigned_node,
            .counter = received.data.counter,
            .tiltX = received.data.tiltX,
            .tiltY = received.data.tiltY,
            .vibration_magnitude = received.data.vibration_magnitude,
            .vibration_detected = received.data.vibration_detected,
            .battery_voltage = received.data.battery_voltage,
            .battery_percentage = received.data.battery_percentage,
            .sos_active = false,
            .danger_level = received.data.danger_level,
            .fast_mode = received.data.fast_mode,
            .buzzer_on = received.data.buzzer_on,
            .last_cmd_seq = received.data.last_cmd_seq
        };

        const uint8_t nid = server_data.node_id;
        bool queue_sos = false;

        if (received.data.sos_active) {
            TickType_t now = xTaskGetTickCount();
            xSemaphoreTake(sos_state_mux, portMAX_DELAY);
            bool in_dedupe = sos_seen[nid] &&
                             (now - last_sos_tick[nid]) < pdMS_TO_TICKS(SOS_DEDUPE_MS);
            if (!in_dedupe && !sos_pending[nid]) {
                sos_pending[nid] = true;
                queue_sos = true;
                server_data.sos_active = true;
            }
            xSemaphoreGive(sos_state_mux);

            if (queue_sos) {
                ESP_LOGW(TAG, "!!! SOS from NODE %u !!!", nid);
            } else {
                ESP_LOGI(TAG, "[NODE %u] Repeat SOS packet deduped", nid);
            }
        }

        if (received.data.sos_active || received.data.danger_level >= 3) {
            broadcast_local_emergency_buzzer();
        }

        ESP_LOGI(TAG,
                 "[NODE %u] Counter:%lu | Pitch:%.2f | Roll:%.2f | "
                 "Vibration:%.3fg (%s) | Battery:%.2fV %.1f%% | SOS:%s | "
                 "Level:%u Fast:%s Buzzer:%s Ack:%u",
                 server_data.node_id,
                 (unsigned long)server_data.counter,
                 server_data.tiltX,
                 server_data.tiltY,
                 server_data.vibration_magnitude,
                 server_data.vibration_detected ? "DETECTED" : "clear",
                 server_data.battery_voltage,
                 server_data.battery_percentage,
                 server_data.sos_active ? "ACTIVE" : "no",
                 (unsigned int)server_data.danger_level,
                 server_data.fast_mode ? "yes" : "no",
                 server_data.buzzer_on ? "ON" : "off",
                 (unsigned int)server_data.last_cmd_seq);

        if (queue_sos) {
            if (xQueueSend(sos_queue, &server_data, 0) != pdTRUE) {
                ESP_LOGE(TAG, "SOS queue full; clearing pending flag for NODE %u", nid);
                xSemaphoreTake(sos_state_mux, portMAX_DELAY);
                sos_pending[nid] = false;
                xSemaphoreGive(sos_state_mux);
            }
        } else {
            ring_push(&server_data);
        }
    }
}
