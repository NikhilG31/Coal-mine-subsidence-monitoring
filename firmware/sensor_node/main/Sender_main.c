#include <math.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <string.h>

#include "driver/gpio.h"
#include "driver/i2c.h"
#include "esp_adc/adc_cali.h"
#include "esp_adc/adc_cali_scheme.h"
#include "esp_adc/adc_oneshot.h"
#include "esp_log.h"
#include "esp_mac.h"
#include "esp_netif.h"
#include "esp_now.h"
#include "esp_task_wdt.h"
#include "esp_timer.h"
#include "esp_wifi.h"
#include "freertos/FreeRTOS.h"
#include "freertos/semphr.h"
#include "freertos/task.h"
#include "nvs_flash.h"
#include "sdkconfig.h"

static const char *TAG = "espnow_sensor";

#define I2C_MASTER_SCL_IO          21
#define I2C_MASTER_SDA_IO          22
#define I2C_MASTER_NUM             I2C_NUM_0
#define I2C_MASTER_FREQ_HZ         100000
#define I2C_MASTER_TX_BUF_DISABLE  0
#define I2C_MASTER_RX_BUF_DISABLE  0

#define MPU6050_ADDR               0x68
#define MPU6050_REG_PWR_MGMT_1     0x6B
#define MPU6050_REG_ACCEL_XOUT     0x3B
#define MPU6050_BOOT_RETRIES       5

#define VIBRATION_SENSOR_PIN       GPIO_NUM_4
#define RECALIBRATE_BUTTON_PIN     GPIO_NUM_18
#define SOS_BUTTON_PIN             GPIO_NUM_19

#define SOS_HOLD_MS                CONFIG_NODE_SOS_HOLD_MS
#define RECAL_HOLD_MS              CONFIG_NODE_RECAL_HOLD_MS
#define SOS_RETRY_GAP_MS           250
#define SOS_ACK_WAIT_MS            200
#define SOS_MAX_RETRIES            20

#define BUZZER_PIN                 ((gpio_num_t)CONFIG_NODE_BUZZER_PIN)
#define BUZZER_ACTIVE_LEVEL        1
#define BUZZER_AUTO_OFF_MS         60000

#define WIFI_CHANNEL               CONFIG_NODE_WIFI_CHANNEL
#define TWDT_TIMEOUT_MS            15000

#define WINDOW_SAMPLES             100
#define SAMPLE_PERIOD_MS           10
#define CAL_WINDOWS                5
#define SEND_INTERVAL_NORMAL_MS    5000
#define SEND_INTERVAL_FAST_MS      2000
#define MEASUREMENT_WINDOW_MS      (WINDOW_SAMPLES * SAMPLE_PERIOD_MS)

_Static_assert(SEND_INTERVAL_FAST_MS > MEASUREMENT_WINDOW_MS,
               "fast interval must be longer than the measurement window");

/* Hysteresis: a metric must fall this far below a threshold before the level steps down. */
#define TILT_HYSTERESIS_DEG        0.1f
#define VIB_HYSTERESIS_G           0.01f

#define PLACEHOLDER_BATTERY_VOLTAGE     3.85f
#define PLACEHOLDER_BATTERY_PERCENTAGE  82.0f

#define BATT_ADC_GPIO                 CONFIG_NODE_BATTERY_ADC_GPIO
#define BATT_DIVIDER_RATIO            ((float)CONFIG_NODE_BATTERY_DIVIDER_RATIO_X1000 / 1000.0f)
#define BATT_FULL_MV                  ((float)CONFIG_NODE_BATTERY_FULL_MV)
#define BATT_EMPTY_MV                 ((float)CONFIG_NODE_BATTERY_EMPTY_MV)
#define BATT_ADC_SAMPLES              16
#define BATT_EMA_ALPHA                0.25f

#ifndef M_PI
#define M_PI 3.14159265358979323846
#endif

/* Gateway receiver's Wi-Fi STA MAC address (overridden from CONFIG_NODE_GATEWAY_MAC). */
static uint8_t receiver_mac[6] = {
    0x38, 0x3E, 0x51, 0x57, 0x63, 0x50
};

/*
 * 37-byte ESP-NOW payload (frozen wire format).
 */
typedef struct __attribute__((packed)) {
    uint8_t  mac_address[6];
    uint32_t counter;
    float    tiltX;                 /* Pitch change from startup baseline */
    float    tiltY;                 /* Roll change from startup baseline */
    float    vibration_magnitude;   /* MPU6050 vibration RMS in g */
    bool     vibration_detected;    /* Direct SW160 digital state */
    float    battery_voltage;       /* Measured battery voltage (V) */
    float    battery_percentage;    /* Estimated battery state of charge (%) */
    bool     sos_active;            /* true = SOS button was held >= 2s */
    uint8_t  danger_level;          /* 0 normal, 1 watch, 2 warning, 3 critical */
    bool     fast_mode;             /* true = reporting every 2 s */
    bool     buzzer_on;             /* true = buzzer currently sounding */
    uint16_t last_cmd_seq;          /* last server command applied */
} payload_t;

_Static_assert(sizeof(payload_t) == 37, "payload_t must be 37 bytes");

static uint8_t  sender_mac[6];
static uint32_t packet_counter = 0;

static volatile bool sw160_event_latched   = false;
static volatile bool recalibrate_requested = false;
static volatile bool sos_event_latched     = false;
static portMUX_TYPE  sw160_mux             = portMUX_INITIALIZER_UNLOCKED;

static payload_t         latest_packet;
static TaskHandle_t      sos_task_handle = NULL;
static SemaphoreHandle_t espnow_tx_mux   = NULL;
static SemaphoreHandle_t tx_ack_sem      = NULL;
static volatile bool     last_tx_success = false;

static adc_oneshot_unit_handle_t batt_adc_handle  = NULL;
static adc_cali_handle_t         batt_cali_handle = NULL;
static adc_channel_t             batt_adc_channel = ADC_CHANNEL_6;
static bool                      batt_adc_ready   = false;
static float                     batt_ema_mv      = 0.0f;
static bool                      batt_ema_seeded  = false;

/* ------------------------------------------------------------------------- */
/* Battery ADC monitoring                                                    */
/* ------------------------------------------------------------------------- */

static void battery_adc_init(void)
{
    adc_unit_t unit = ADC_UNIT_1;
    adc_channel_t chan = ADC_CHANNEL_6;

    esp_err_t err = adc_oneshot_io_to_channel(BATT_ADC_GPIO, &unit, &chan);
    if (err != ESP_OK || unit != ADC_UNIT_1) {
        ESP_LOGE(TAG, "GPIO %d is not a valid ADC1 pin (%s); battery ADC disabled",
                 BATT_ADC_GPIO, esp_err_to_name(err));
        return;
    }

    adc_oneshot_unit_init_cfg_t unit_cfg = {
        .unit_id = unit,
        .ulp_mode = ADC_ULP_MODE_DISABLE,
    };
    err = adc_oneshot_new_unit(&unit_cfg, &batt_adc_handle);
    if (err != ESP_OK) {
        ESP_LOGE(TAG, "ADC1 init failed (%s); battery ADC disabled", esp_err_to_name(err));
        return;
    }

    adc_oneshot_chan_cfg_t chan_cfg = {
        .atten = ADC_ATTEN_DB_12,
        .bitwidth = ADC_BITWIDTH_DEFAULT,
    };
    err = adc_oneshot_config_channel(batt_adc_handle, chan, &chan_cfg);
    if (err != ESP_OK) {
        ESP_LOGE(TAG, "ADC1 channel config failed (%s); battery ADC disabled",
                 esp_err_to_name(err));
        adc_oneshot_del_unit(batt_adc_handle);
        batt_adc_handle = NULL;
        return;
    }

#if ADC_CALI_SCHEME_CURVE_FITTING_SUPPORTED
    adc_cali_curve_fitting_config_t cal_cfg = {
        .unit_id = unit,
        .chan = chan,
        .atten = ADC_ATTEN_DB_12,
        .bitwidth = ADC_BITWIDTH_DEFAULT,
    };
    if (adc_cali_create_scheme_curve_fitting(&cal_cfg, &batt_cali_handle) != ESP_OK) {
        batt_cali_handle = NULL;
    }
#elif ADC_CALI_SCHEME_LINE_FITTING_SUPPORTED
    adc_cali_line_fitting_config_t cal_cfg = {
        .unit_id = unit,
        .atten = ADC_ATTEN_DB_12,
        .bitwidth = ADC_BITWIDTH_DEFAULT,
    };
    if (adc_cali_create_scheme_line_fitting(&cal_cfg, &batt_cali_handle) != ESP_OK) {
        batt_cali_handle = NULL;
    }
#endif

    batt_adc_channel = chan;
    batt_adc_ready = true;
    ESP_LOGI(TAG, "Battery ADC ready on GPIO %d (ADC1 ch %d, ratio %.3fx, cal=%s)",
             BATT_ADC_GPIO, (int)chan, BATT_DIVIDER_RATIO,
             batt_cali_handle ? "efuse" : "raw-fallback");
}

static float battery_mv_to_pct(float mv)
{
    /* Piecewise-linear 3.7 V Li-ion discharge curve normalized over [EMPTY..FULL]. */
    static const struct {
        float frac;
        float pct;
    } lut[] = {
        { 1.000f, 100.0f }, /* 4.20 V */
        { 0.883f,  90.0f }, /* 4.06 V */
        { 0.817f,  80.0f }, /* 3.98 V */
        { 0.767f,  70.0f }, /* 3.92 V */
        { 0.725f,  60.0f }, /* 3.87 V */
        { 0.683f,  50.0f }, /* 3.82 V */
        { 0.658f,  40.0f }, /* 3.79 V */
        { 0.625f,  30.0f }, /* 3.75 V */
        { 0.583f,  20.0f }, /* 3.70 V */
        { 0.500f,  10.0f }, /* 3.60 V */
        { 0.375f,   5.0f }, /* 3.45 V */
        { 0.000f,   0.0f }, /* 3.00 V */
    };

    const float span = BATT_FULL_MV - BATT_EMPTY_MV;
    if (span <= 0.0f) {
        return 0.0f;
    }

    float frac = (mv - BATT_EMPTY_MV) / span;
    if (frac >= 1.0f) {
        return 100.0f;
    }
    if (frac <= 0.0f) {
        return 0.0f;
    }

    for (size_t i = 0; i < (sizeof(lut) / sizeof(lut[0])) - 1; i++) {
        if (frac >= lut[i + 1].frac) {
            float seg = (frac - lut[i + 1].frac) / (lut[i].frac - lut[i + 1].frac);
            return lut[i + 1].pct + seg * (lut[i].pct - lut[i + 1].pct);
        }
    }
    return 0.0f;
}

static void read_battery_status(float *voltage_v, float *percentage)
{
    if (!batt_adc_ready || batt_adc_handle == NULL) {
        *voltage_v = PLACEHOLDER_BATTERY_VOLTAGE;
        *percentage = PLACEHOLDER_BATTERY_PERCENTAGE;
        return;
    }

    int32_t sum_mv = 0;
    int valid_samples = 0;

    for (int i = 0; i < BATT_ADC_SAMPLES; i++) {
        int raw = 0;
        if (adc_oneshot_read(batt_adc_handle, batt_adc_channel, &raw) != ESP_OK) {
            continue;
        }
        int pin_mv = 0;
        if (batt_cali_handle != NULL &&
            adc_cali_raw_to_voltage(batt_cali_handle, raw, &pin_mv) == ESP_OK) {
            sum_mv += pin_mv;
        } else {
            sum_mv += (raw * 3300) / 4095;
        }
        valid_samples++;
    }

    if (valid_samples == 0) {
        *voltage_v = batt_ema_seeded ? (batt_ema_mv / 1000.0f) : PLACEHOLDER_BATTERY_VOLTAGE;
        *percentage = batt_ema_seeded ? battery_mv_to_pct(batt_ema_mv) : PLACEHOLDER_BATTERY_PERCENTAGE;
        return;
    }

    float avg_pin_mv = (float)sum_mv / (float)valid_samples;
    float batt_mv = avg_pin_mv * BATT_DIVIDER_RATIO;

    if (!batt_ema_seeded) {
        batt_ema_mv = batt_mv;
        batt_ema_seeded = true;
    } else {
        batt_ema_mv = (BATT_EMA_ALPHA * batt_mv) + ((1.0f - BATT_EMA_ALPHA) * batt_ema_mv);
    }

    *voltage_v = batt_ema_mv / 1000.0f;
    *percentage = battery_mv_to_pct(batt_ema_mv);
}

/* ------------------------------------------------------------------------- */
/* Watchdog helpers                                                          */
/* ------------------------------------------------------------------------- */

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

static bool confirm_button_hold(gpio_num_t pin, uint32_t hold_ms)
{
    uint32_t elapsed = 0;
    const uint32_t poll_ms = 50;

    while (elapsed < hold_ms) {
        if (gpio_get_level(pin) != 0) {
            return false;
        }
        vTaskDelay(pdMS_TO_TICKS(poll_ms));
        esp_task_wdt_reset();
        elapsed += poll_ms;
    }
    return (gpio_get_level(pin) == 0);
}

static void wait_button_release(gpio_num_t pin)
{
    while (gpio_get_level(pin) == 0) {
        vTaskDelay(pdMS_TO_TICKS(100));
        esp_task_wdt_reset();
    }
}

static void parse_gateway_mac_config(void)
{
    unsigned int b[6] = {0};
    if (sscanf(CONFIG_NODE_GATEWAY_MAC, "%2x:%2x:%2x:%2x:%2x:%2x",
               &b[0], &b[1], &b[2], &b[3], &b[4], &b[5]) == 6) {
        for (int i = 0; i < 6; i++) {
            receiver_mac[i] = (uint8_t)b[i];
        }
    } else {
        ESP_LOGW(TAG, "Invalid CONFIG_NODE_GATEWAY_MAC '%s'; using fallback MAC",
                 CONFIG_NODE_GATEWAY_MAC);
    }
}

/* ------------------------------------------------------------------------- */
/* Danger level classification                                               */
/* ------------------------------------------------------------------------- */

typedef enum { LVL_NORMAL = 0, LVL_WATCH, LVL_WARNING, LVL_CRITICAL } level_t;

static const float TILT_THRESHOLDS_DEG[3] = { 0.5f, 1.0f, 2.0f };
static const float VIB_THRESHOLDS_G[3]    = { 0.05f, 0.15f, 0.30f };
static const char *const LEVEL_NAMES[4]   = { "NORMAL", "WATCH", "WARNING", "CRITICAL" };

static level_t classify_level(float value, const float up[3], float hysteresis,
                              level_t prev)
{
    level_t lvl = prev;

    while (lvl < LVL_CRITICAL && value >= up[lvl]) {
        lvl++;
    }
    while (lvl > LVL_NORMAL && value < up[lvl - 1] - hysteresis) {
        lvl--;
    }
    return lvl;
}

/* ------------------------------------------------------------------------- */
/* Server commands (gateway -> node) and node status                         */
/* ------------------------------------------------------------------------- */

#define CMD_MAGIC  0xA5

enum {
    CMD_BUZZER_ON     = 1,
    CMD_BUZZER_OFF    = 2,
    CMD_RESUME_NORMAL = 3,
};

typedef struct __attribute__((packed)) {
    uint8_t  magic;
    uint8_t  cmd;
    uint8_t  target_mac[6];
    uint16_t seq;            /* 1..65535 from server; 0 = local gateway emergency */
} command_t;

_Static_assert(sizeof(command_t) == 10, "command_t must be 10 bytes");

static volatile uint8_t  current_danger_level = LVL_NORMAL;
static volatile bool     fast_mode            = false;
static volatile bool     buzzer_is_on         = false;
static volatile uint16_t last_cmd_seq         = 0;
static volatile bool     resume_requested     = false;
static esp_timer_handle_t buzzer_timer        = NULL;

static void fill_status_fields(payload_t *p)
{
    p->danger_level = current_danger_level;
    p->fast_mode    = fast_mode;
    p->buzzer_on    = buzzer_is_on;
    p->last_cmd_seq = last_cmd_seq;
}

static bool take_resume_request(void)
{
    bool requested;

    portENTER_CRITICAL(&sw160_mux);
    requested = resume_requested;
    resume_requested = false;
    portEXIT_CRITICAL(&sw160_mux);

    return requested;
}

static void buzzer_set(bool on)
{
    gpio_set_level(BUZZER_PIN, on ? BUZZER_ACTIVE_LEVEL : !BUZZER_ACTIVE_LEVEL);
    buzzer_is_on = on;
}

static void buzzer_timeout_cb(void *arg)
{
    (void)arg;
    buzzer_set(false);
    ESP_LOGW(TAG, "Buzzer auto-off after %d ms", BUZZER_AUTO_OFF_MS);
}

static void buzzer_init(void)
{
    gpio_config_t conf = {
        .pin_bit_mask = (1ULL << BUZZER_PIN),
        .mode = GPIO_MODE_OUTPUT,
        .pull_up_en = GPIO_PULLUP_DISABLE,
        .pull_down_en = GPIO_PULLDOWN_DISABLE,
        .intr_type = GPIO_INTR_DISABLE
    };
    ESP_ERROR_CHECK(gpio_config(&conf));
    gpio_set_level(BUZZER_PIN, !BUZZER_ACTIVE_LEVEL);

    const esp_timer_create_args_t timer_args = {
        .callback = buzzer_timeout_cb,
        .name = "buzzer_off"
    };
    ESP_ERROR_CHECK(esp_timer_create(&timer_args, &buzzer_timer));

    ESP_LOGI(TAG, "Buzzer enabled on GPIO %d", BUZZER_PIN);
}

static void on_command_recv(const esp_now_recv_info_t *info,
                            const uint8_t *data, int len)
{
    static const uint8_t broadcast_mac[6] = {
        0xFF, 0xFF, 0xFF, 0xFF, 0xFF, 0xFF
    };

    if (info == NULL || info->src_addr == NULL || data == NULL) {
        return;
    }
    if (len != (int)sizeof(command_t)) {
        return;
    }
    if (memcmp(info->src_addr, receiver_mac, 6) != 0) {
        return;
    }

    command_t cmd;
    memcpy(&cmd, data, sizeof(cmd));

    if (cmd.magic != CMD_MAGIC) {
        return;
    }
    if (memcmp(cmd.target_mac, sender_mac, 6) != 0 &&
        memcmp(cmd.target_mac, broadcast_mac, 6) != 0) {
        return;
    }

    /* seq == 0 is reserved for local gateway emergency buzzer without touching last_cmd_seq. */
    if (cmd.seq == 0) {
        if (cmd.cmd == CMD_BUZZER_ON) {
            esp_timer_stop(buzzer_timer);
            buzzer_set(true);
            esp_timer_start_once(buzzer_timer, (uint64_t)BUZZER_AUTO_OFF_MS * 1000ULL);
            ESP_LOGW(TAG, "Local gateway emergency: BUZZER ON");
        }
        return;
    }

    if (cmd.seq == last_cmd_seq) {
        ESP_LOGI(TAG, "Repeat command seq %u ignored", (unsigned)cmd.seq);
        return;
    }

    switch (cmd.cmd) {
    case CMD_BUZZER_ON:
        esp_timer_stop(buzzer_timer);
        buzzer_set(true);
        esp_timer_start_once(buzzer_timer, (uint64_t)BUZZER_AUTO_OFF_MS * 1000ULL);
        ESP_LOGW(TAG, "Command: BUZZER ON (seq %u)", (unsigned)cmd.seq);
        break;

    case CMD_BUZZER_OFF:
        esp_timer_stop(buzzer_timer);
        buzzer_set(false);
        ESP_LOGW(TAG, "Command: BUZZER OFF (seq %u)", (unsigned)cmd.seq);
        break;

    case CMD_RESUME_NORMAL:
        portENTER_CRITICAL(&sw160_mux);
        resume_requested = true;
        portEXIT_CRITICAL(&sw160_mux);
        ESP_LOGW(TAG, "Command: RESUME NORMAL (seq %u)", (unsigned)cmd.seq);
        break;

    default:
        ESP_LOGW(TAG, "Unknown command %u ignored", (unsigned)cmd.cmd);
        return;
    }

    last_cmd_seq = cmd.seq;
}

/* ------------------------------------------------------------------------- */
/* GPIO ISRs and state helpers                                               */
/* ------------------------------------------------------------------------- */

static void IRAM_ATTR sw160_gpio_isr_handler(void *arg)
{
    (void)arg;
    portENTER_CRITICAL_ISR(&sw160_mux);
    sw160_event_latched = true;
    portEXIT_CRITICAL_ISR(&sw160_mux);
}

static bool sw160_take_event(void)
{
    bool detected;
    portENTER_CRITICAL(&sw160_mux);
    detected = sw160_event_latched;
    sw160_event_latched = false;
    portEXIT_CRITICAL(&sw160_mux);
    return detected;
}

static void IRAM_ATTR recalibrate_button_isr_handler(void *arg)
{
    (void)arg;
    portENTER_CRITICAL_ISR(&sw160_mux);
    recalibrate_requested = true;
    portEXIT_CRITICAL_ISR(&sw160_mux);
}

static bool take_recalibrate_request(void)
{
    bool requested;
    portENTER_CRITICAL(&sw160_mux);
    requested = recalibrate_requested;
    recalibrate_requested = false;
    portEXIT_CRITICAL(&sw160_mux);
    return requested;
}

static void IRAM_ATTR sos_button_isr_handler(void *arg)
{
    (void)arg;
    BaseType_t higher_priority_woken = pdFALSE;
    if (sos_task_handle != NULL) {
        vTaskNotifyGiveFromISR(sos_task_handle, &higher_priority_woken);
    }
    portYIELD_FROM_ISR(higher_priority_woken);
}

static bool sos_take_event(void)
{
    bool pending;
    portENTER_CRITICAL(&sw160_mux);
    pending = sos_event_latched;
    sos_event_latched = false;
    portEXIT_CRITICAL(&sw160_mux);
    return pending;
}

static uint32_t next_packet_counter(void)
{
    uint32_t value;
    portENTER_CRITICAL(&sw160_mux);
    /* Post-increment so both cold boot and post-calibration start at counter 0. */
    value = packet_counter++;
    portEXIT_CRITICAL(&sw160_mux);
    return value;
}

static void reset_packet_counter(void)
{
    portENTER_CRITICAL(&sw160_mux);
    packet_counter = 0;
    portEXIT_CRITICAL(&sw160_mux);
}

static void on_sent(const esp_now_send_info_t *tx_info,
                    esp_now_send_status_t status)
{
    (void)tx_info;
    last_tx_success = (status == ESP_NOW_SEND_SUCCESS);
    if (tx_ack_sem != NULL) {
        xSemaphoreGive(tx_ack_sem);
    }
    if (status == ESP_NOW_SEND_SUCCESS) {
        ESP_LOGI(TAG, "ESP-NOW packet delivered to gateway");
    } else {
        ESP_LOGW(TAG, "ESP-NOW delivery failed");
    }
}

/*
 * Dedicated task: monitors SOS button (GPIO19), requires a continuous 2 s hold,
 * latches the backup flag, and retries ESP-NOW send until callback ACK succeeds.
 */
static void sos_task(void *arg)
{
    (void)arg;
    twdt_init_and_subscribe_current();

    while (1) {
        ulTaskNotifyTake(pdTRUE, pdMS_TO_TICKS(500));
        esp_task_wdt_reset();

        if (gpio_get_level(SOS_BUTTON_PIN) != 0) {
            continue;
        }

        ESP_LOGI(TAG, "SOS button pressed; hold for %d ms to trigger...", SOS_HOLD_MS);
        if (!confirm_button_hold(SOS_BUTTON_PIN, SOS_HOLD_MS)) {
            ESP_LOGI(TAG, "SOS button released before %d ms; ignored", SOS_HOLD_MS);
            continue;
        }

        ESP_LOGW(TAG, "SOS CONFIRMED (%d ms hold)! Sending SOS to gateway.", SOS_HOLD_MS);

        portENTER_CRITICAL(&sw160_mux);
        sos_event_latched = true;
        portEXIT_CRITICAL(&sw160_mux);

        payload_t sos_packet;
        portENTER_CRITICAL(&sw160_mux);
        sos_packet = latest_packet;
        portEXIT_CRITICAL(&sw160_mux);

        fill_status_fields(&sos_packet);
        sos_packet.sos_active = true;

        bool acked = false;
        for (int attempt = 0; attempt < SOS_MAX_RETRIES; attempt++) {
            esp_task_wdt_reset();
            sos_packet.counter = next_packet_counter();

            xSemaphoreTake(espnow_tx_mux, portMAX_DELAY);
            xSemaphoreTake(tx_ack_sem, 0);
            last_tx_success = false;
            esp_err_t err = esp_now_send(
                receiver_mac, (const uint8_t *)&sos_packet, sizeof(sos_packet));
            bool got_cb = (err == ESP_OK) &&
                          (xSemaphoreTake(tx_ack_sem, pdMS_TO_TICKS(SOS_ACK_WAIT_MS)) == pdTRUE);
            bool ok = got_cb && last_tx_success;
            xSemaphoreGive(espnow_tx_mux);

            if (err == ESP_OK) {
                ESP_LOGW(TAG, "SOS TX #%lu (attempt %d/%d, ack=%s)",
                         (unsigned long)sos_packet.counter,
                         attempt + 1, SOS_MAX_RETRIES,
                         ok ? "OK" : "pending");
            } else {
                ESP_LOGE(TAG, "SOS send error: %s", esp_err_to_name(err));
            }

            if (ok) {
                acked = true;
                break;
            }
            vTaskDelay(pdMS_TO_TICKS(SOS_RETRY_GAP_MS));
        }

        if (!acked) {
            ESP_LOGE(TAG, "SOS not acknowledged after %d attempts; backup flag remains latched",
                     SOS_MAX_RETRIES);
        }

        wait_button_release(SOS_BUTTON_PIN);
    }
}

/* ------------------------------------------------------------------------- */
/* I2C & MPU-6050                                                            */
/* ------------------------------------------------------------------------- */

static esp_err_t i2c_master_init(void)
{
    i2c_config_t conf = {
        .mode = I2C_MODE_MASTER,
        .sda_io_num = I2C_MASTER_SDA_IO,
        .sda_pullup_en = GPIO_PULLUP_ENABLE,
        .scl_io_num = I2C_MASTER_SCL_IO,
        .scl_pullup_en = GPIO_PULLUP_ENABLE,
        .master.clk_speed = I2C_MASTER_FREQ_HZ,
    };

    esp_err_t err = i2c_param_config(I2C_MASTER_NUM, &conf);
    if (err != ESP_OK) {
        return err;
    }

    return i2c_driver_install(I2C_MASTER_NUM, conf.mode,
                              I2C_MASTER_TX_BUF_DISABLE,
                              I2C_MASTER_RX_BUF_DISABLE, 0);
}

static esp_err_t mpu6050_init_sensor(void)
{
    uint8_t wake_data[2] = { MPU6050_REG_PWR_MGMT_1, 0x00 };
    esp_err_t err = i2c_master_write_to_device(
        I2C_MASTER_NUM, MPU6050_ADDR, wake_data, sizeof(wake_data),
        pdMS_TO_TICKS(1000));

    if (err != ESP_OK) {
        return err;
    }

    uint8_t accel_config[2] = { 0x1C, 0x00 };
    return i2c_master_write_to_device(
        I2C_MASTER_NUM, MPU6050_ADDR, accel_config,
        sizeof(accel_config), pdMS_TO_TICKS(1000));
}

static void sw160_gpio_init(void)
{
    gpio_config_t io_conf = {
        .pin_bit_mask = (1ULL << VIBRATION_SENSOR_PIN),
        .mode = GPIO_MODE_INPUT,
        .pull_up_en = GPIO_PULLUP_DISABLE,
        .pull_down_en = GPIO_PULLDOWN_ENABLE,
        .intr_type = GPIO_INTR_POSEDGE
    };
    ESP_ERROR_CHECK(gpio_config(&io_conf));

    esp_err_t isr_err = gpio_install_isr_service(ESP_INTR_FLAG_IRAM);
    if (isr_err != ESP_OK && isr_err != ESP_ERR_INVALID_STATE) {
        ESP_ERROR_CHECK(isr_err);
    }

    ESP_ERROR_CHECK(gpio_isr_handler_add(
        VIBRATION_SENSOR_PIN, sw160_gpio_isr_handler, NULL));

    ESP_LOGI(TAG, "SW160 rising-edge interrupt enabled on GPIO %d",
             VIBRATION_SENSOR_PIN);
}

static void recalibrate_button_init(void)
{
    gpio_config_t button_conf = {
        .pin_bit_mask = (1ULL << RECALIBRATE_BUTTON_PIN),
        .mode = GPIO_MODE_INPUT,
        .pull_up_en = GPIO_PULLUP_ENABLE,
        .pull_down_en = GPIO_PULLDOWN_DISABLE,
        .intr_type = GPIO_INTR_NEGEDGE
    };
    ESP_ERROR_CHECK(gpio_config(&button_conf));

    ESP_ERROR_CHECK(gpio_isr_handler_add(
        RECALIBRATE_BUTTON_PIN, recalibrate_button_isr_handler, NULL));

    ESP_LOGI(TAG, "Recalibration button enabled on GPIO %d (hold %d ms to recalibrate)",
             RECALIBRATE_BUTTON_PIN, RECAL_HOLD_MS);
}

static void sos_button_init(void)
{
    gpio_config_t sos_conf = {
        .pin_bit_mask = (1ULL << SOS_BUTTON_PIN),
        .mode = GPIO_MODE_INPUT,
        .pull_up_en = GPIO_PULLUP_ENABLE,
        .pull_down_en = GPIO_PULLDOWN_DISABLE,
        .intr_type = GPIO_INTR_NEGEDGE
    };
    ESP_ERROR_CHECK(gpio_config(&sos_conf));

    ESP_ERROR_CHECK(gpio_isr_handler_add(
        SOS_BUTTON_PIN, sos_button_isr_handler, NULL));

    ESP_LOGI(TAG, "SOS button enabled on GPIO %d (hold %d ms to trigger)",
             SOS_BUTTON_PIN, SOS_HOLD_MS);
}

static bool read_accel(float *ax, float *ay, float *az)
{
    uint8_t reg = MPU6050_REG_ACCEL_XOUT;
    uint8_t data[6];

    esp_err_t err = i2c_master_write_read_device(
        I2C_MASTER_NUM, MPU6050_ADDR, &reg, 1,
        data, sizeof(data), pdMS_TO_TICKS(100));

    if (err != ESP_OK) {
        return false;
    }

    int16_t raw_x = (int16_t)(((uint16_t)data[0] << 8) | data[1]);
    int16_t raw_y = (int16_t)(((uint16_t)data[2] << 8) | data[3]);
    int16_t raw_z = (int16_t)(((uint16_t)data[4] << 8) | data[5]);

    *ax = (float)raw_x / 16384.0f;
    *ay = (float)raw_y / 16384.0f;
    *az = (float)raw_z / 16384.0f;
    return true;
}

static bool measure_window(float *roll, float *pitch,
                           float *rms, float *peak)
{
    float magnitude[WINDOW_SAMPLES];
    float sum_magnitude = 0.0f;
    float sum_roll = 0.0f;
    float sum_pitch = 0.0f;

    TickType_t last_wake = xTaskGetTickCount();
    const TickType_t sample_ticks = pdMS_TO_TICKS(SAMPLE_PERIOD_MS);

    for (int i = 0; i < WINDOW_SAMPLES; i++) {
        float ax, ay, az;

        if ((i % 25) == 0) {
            esp_task_wdt_reset();
        }

        if (!read_accel(&ax, &ay, &az)) {
            return false;
        }

        magnitude[i] = sqrtf(ax * ax + ay * ay + az * az);
        sum_magnitude += magnitude[i];

        sum_roll += atan2f(ay, az) * (180.0f / (float)M_PI);
        sum_pitch += atan2f(-ax, sqrtf(ay * ay + az * az))
                     * (180.0f / (float)M_PI);

        vTaskDelayUntil(&last_wake, sample_ticks);
    }

    const float mean_magnitude = sum_magnitude / (float)WINDOW_SAMPLES;
    float sum_squared = 0.0f;
    float peak_value = 0.0f;

    for (int i = 0; i < WINDOW_SAMPLES; i++) {
        const float deviation = magnitude[i] - mean_magnitude;
        sum_squared += deviation * deviation;

        const float absolute_deviation = fabsf(deviation);
        if (absolute_deviation > peak_value) {
            peak_value = absolute_deviation;
        }
    }

    *rms = sqrtf(sum_squared / (float)WINDOW_SAMPLES);
    *peak = peak_value;
    *roll = sum_roll / (float)WINDOW_SAMPLES;
    *pitch = sum_pitch / (float)WINDOW_SAMPLES;

    return true;
}

static bool calibrate_tilt(float *base_roll, float *base_pitch)
{
    float roll_sum = 0.0f;
    float pitch_sum = 0.0f;
    int valid_windows = 0;

    ESP_LOGI(TAG, "Tilt calibration started.");
    ESP_LOGW(TAG, "Keep the sensor still for approximately 5 seconds.");

    for (int i = 0; i < CAL_WINDOWS; i++) {
        float roll, pitch, rms, peak;
        esp_task_wdt_reset();

        if (measure_window(&roll, &pitch, &rms, &peak)) {
            roll_sum += roll;
            pitch_sum += pitch;
            valid_windows++;
        } else {
            ESP_LOGW(TAG, "Calibration window %d failed", i + 1);
        }
    }

    if (valid_windows == 0) {
        ESP_LOGE(TAG, "Calibration failed: no valid MPU6050 readings");
        return false;
    }

    *base_roll = roll_sum / (float)valid_windows;
    *base_pitch = pitch_sum / (float)valid_windows;

    ESP_LOGI(TAG, "Baseline pitch=%.2f deg, roll=%.2f deg",
             *base_pitch, *base_roll);
    return true;
}

static void espnow_init(void)
{
    ESP_ERROR_CHECK(esp_now_init());
    ESP_ERROR_CHECK(esp_now_register_send_cb(on_sent));
    ESP_ERROR_CHECK(esp_now_register_recv_cb(on_command_recv));

    esp_now_peer_info_t peer_info = {0};
    memcpy(peer_info.peer_addr, receiver_mac, 6);
    peer_info.channel = WIFI_CHANNEL;
    peer_info.ifidx = WIFI_IF_STA;
    peer_info.encrypt = false;

    if (!esp_now_is_peer_exist(receiver_mac)) {
        ESP_ERROR_CHECK(esp_now_add_peer(&peer_info));
    }

    ESP_LOGI(TAG, "ESP-NOW peer %02X:%02X:%02X:%02X:%02X:%02X configured on channel %d",
             receiver_mac[0], receiver_mac[1], receiver_mac[2],
             receiver_mac[3], receiver_mac[4], receiver_mac[5], WIFI_CHANNEL);
}

void app_main(void)
{
    esp_err_t ret = nvs_flash_init();
    if (ret == ESP_ERR_NVS_NO_FREE_PAGES ||
        ret == ESP_ERR_NVS_NEW_VERSION_FOUND) {
        ESP_ERROR_CHECK(nvs_flash_erase());
        ret = nvs_flash_init();
    }
    ESP_ERROR_CHECK(ret);

    parse_gateway_mac_config();

    espnow_tx_mux = xSemaphoreCreateMutex();
    tx_ack_sem    = xSemaphoreCreateBinary();
    if (espnow_tx_mux == NULL || tx_ack_sem == NULL) {
        ESP_LOGE(TAG, "Failed to create RTOS primitives");
        return;
    }

    ESP_ERROR_CHECK(esp_netif_init());
    ESP_ERROR_CHECK(esp_event_loop_create_default());

    wifi_init_config_t wifi_cfg = WIFI_INIT_CONFIG_DEFAULT();
    ESP_ERROR_CHECK(esp_wifi_init(&wifi_cfg));
    ESP_ERROR_CHECK(esp_wifi_set_mode(WIFI_MODE_STA));
    ESP_ERROR_CHECK(esp_wifi_start());
    ESP_ERROR_CHECK(esp_wifi_set_channel(WIFI_CHANNEL, WIFI_SECOND_CHAN_NONE));

    ESP_ERROR_CHECK(esp_read_mac(sender_mac, ESP_MAC_WIFI_STA));
    ESP_LOGI(TAG, "Sender MAC: %02X:%02X:%02X:%02X:%02X:%02X",
             sender_mac[0], sender_mac[1], sender_mac[2],
             sender_mac[3], sender_mac[4], sender_mac[5]);

    sw160_gpio_init();
    recalibrate_button_init();
    buzzer_init();
    battery_adc_init();
    espnow_init();

    /* Seed the "latest reading" so an early SOS still has valid MAC/battery. */
    float batt_v = PLACEHOLDER_BATTERY_VOLTAGE;
    float batt_pct = PLACEHOLDER_BATTERY_PERCENTAGE;
    read_battery_status(&batt_v, &batt_pct);
    memcpy(latest_packet.mac_address, sender_mac, sizeof(sender_mac));
    latest_packet.battery_voltage = batt_v;
    latest_packet.battery_percentage = batt_pct;

    twdt_init_and_subscribe_current();

    BaseType_t task_ok = xTaskCreate(sos_task, "sos_task", 4096, NULL,
                                     configMAX_PRIORITIES - 2, &sos_task_handle);
    if (task_ok != pdPASS) {
        ESP_LOGE(TAG, "Failed to create SOS task");
        return;
    }
    sos_button_init();

    ESP_ERROR_CHECK(i2c_master_init());

    bool mpu_healthy = false;
    for (int attempt = 1; attempt <= MPU6050_BOOT_RETRIES; attempt++) {
        esp_task_wdt_reset();
        esp_err_t mpu_err = mpu6050_init_sensor();
        if (mpu_err == ESP_OK) {
            mpu_healthy = true;
            break;
        }
        ESP_LOGW(TAG, "MPU6050 init attempt %d/%d failed (%s); retrying...",
                 attempt, MPU6050_BOOT_RETRIES, esp_err_to_name(mpu_err));
        delay_ms_feeding_wdt(500);
    }

    float base_roll = 0.0f;
    float base_pitch = 0.0f;
    bool calibrated = false;

    if (mpu_healthy) {
        calibrated = calibrate_tilt(&base_roll, &base_pitch);
        if (!calibrated) {
            ESP_LOGE(TAG, "Startup calibration failed; continuing in fault-tolerant mode");
            mpu_healthy = false;
        }
    } else {
        ESP_LOGE(TAG, "MPU6050 unavailable at startup; continuing with status/SOS packets");
    }

    payload_t packet = {0};
    memcpy(packet.mac_address, sender_mac, sizeof(sender_mac));
    packet.battery_voltage = batt_v;
    packet.battery_percentage = batt_pct;

    ESP_LOGI(TAG, "Sensor node ready. Normal interval: %d s; fast interval: %d s.",
             SEND_INTERVAL_NORMAL_MS / 1000, SEND_INTERVAL_FAST_MS / 1000);

    level_t tilt_lvl = LVL_NORMAL;
    level_t vib_lvl = LVL_NORMAL;
    level_t resume_level = LVL_NORMAL;

    while (1) {
        esp_task_wdt_reset();

        /* Recover MPU6050 / baseline if a previous fault occurred. */
        if (!mpu_healthy) {
            if (mpu6050_init_sensor() == ESP_OK) {
                mpu_healthy = true;
                ESP_LOGI(TAG, "MPU6050 recovered");
                if (!calibrated) {
                    calibrated = calibrate_tilt(&base_roll, &base_pitch);
                }
            }
        }

        if ((take_recalibrate_request() || gpio_get_level(RECALIBRATE_BUTTON_PIN) == 0)) {
            if (confirm_button_hold(RECALIBRATE_BUTTON_PIN, RECAL_HOLD_MS)) {
                ESP_LOGW(TAG, "Recalibration confirmed (%d ms hold). Keep sensor still.",
                         RECAL_HOLD_MS);
                float new_roll = base_roll;
                float new_pitch = base_pitch;
                if (mpu_healthy && calibrate_tilt(&new_roll, &new_pitch)) {
                    base_roll = new_roll;
                    base_pitch = new_pitch;
                    calibrated = true;
                    reset_packet_counter();
                    ESP_LOGI(TAG, "New reference position set (counter reset to 0). Pitch=%.2f deg, Roll=%.2f deg",
                             base_pitch, base_roll);
                } else {
                    ESP_LOGE(TAG, "Recalibration failed; previous reference position retained.");
                }
                wait_button_release(RECALIBRATE_BUTTON_PIN);
                take_recalibrate_request();
                continue;
            } else {
                ESP_LOGI(TAG, "Recalibration ignored (hold for %d ms)", RECAL_HOLD_MS);
                take_recalibrate_request();
            }
        }

        float roll = 0.0f, pitch = 0.0f, vibration_rms = 0.0f, vibration_peak = 0.0f;
        bool window_ok = mpu_healthy && calibrated &&
                         measure_window(&roll, &pitch, &vibration_rms, &vibration_peak);

        if (window_ok) {
            packet.tiltX = pitch - base_pitch;
            packet.tiltY = roll - base_roll;
            packet.vibration_magnitude = vibration_rms;

            tilt_lvl = classify_level(fmaxf(fabsf(packet.tiltX), fabsf(packet.tiltY)),
                                      TILT_THRESHOLDS_DEG, TILT_HYSTERESIS_DEG, tilt_lvl);
            vib_lvl = classify_level(vibration_rms,
                                     VIB_THRESHOLDS_G, VIB_HYSTERESIS_G, vib_lvl);
            level_t danger = (tilt_lvl > vib_lvl) ? tilt_lvl : vib_lvl;

            if (take_resume_request()) {
                fast_mode = false;
                resume_level = danger;
                ESP_LOGW(TAG, "Server resumed normal reporting (level %s)",
                         LEVEL_NAMES[danger]);
            } else if (danger < resume_level) {
                resume_level = danger;
            }

            if (danger >= LVL_WATCH && danger > resume_level && !fast_mode) {
                fast_mode = true;
                ESP_LOGW(TAG, "Danger level %s: switching to %d s reporting",
                         LEVEL_NAMES[danger], SEND_INTERVAL_FAST_MS / 1000);
            }
            current_danger_level = (uint8_t)danger;
        } else {
            if (mpu_healthy) {
                ESP_LOGW(TAG, "MPU6050 measurement failed; sending status packet");
                mpu_healthy = false;
            }
            packet.tiltX = 0.0f;
            packet.tiltY = 0.0f;
            packet.vibration_magnitude = 0.0f;
            if (take_resume_request()) {
                fast_mode = false;
                resume_level = (level_t)current_danger_level;
            }
        }

        packet.vibration_detected = sw160_take_event();
        packet.sos_active = sos_take_event();
        read_battery_status(&batt_v, &batt_pct);
        packet.battery_voltage = batt_v;
        packet.battery_percentage = batt_pct;
        packet.counter = next_packet_counter();
        fill_status_fields(&packet);

        portENTER_CRITICAL(&sw160_mux);
        latest_packet = packet;
        latest_packet.sos_active = false;
        portEXIT_CRITICAL(&sw160_mux);

        xSemaphoreTake(espnow_tx_mux, portMAX_DELAY);
        esp_err_t send_err = esp_now_send(
            receiver_mac, (const uint8_t *)&packet, sizeof(packet));
        xSemaphoreGive(espnow_tx_mux);

        if (send_err == ESP_OK) {
            ESP_LOGI(TAG,
                     "TX #%lu | Pitch:%+.2f deg | Roll:%+.2f deg | "
                     "Vib RMS:%.4f g | Peak:%.4f g | SW160:%s | "
                     "SOS:%s | Battery:%.2f V, %.1f%% | "
                     "Level:%s | Mode:%s | Buzzer:%s | MPU:%s",
                     (unsigned long)packet.counter,
                     packet.tiltX,
                     packet.tiltY,
                     packet.vibration_magnitude,
                     vibration_peak,
                     packet.vibration_detected ? "DETECTED" : "clear",
                     packet.sos_active ? "ACTIVE" : "no",
                     packet.battery_voltage,
                     packet.battery_percentage,
                     LEVEL_NAMES[packet.danger_level],
                     packet.fast_mode ? "FAST 2s" : "normal 5s",
                     packet.buzzer_on ? "ON" : "off",
                     window_ok ? "ok" : "FAULT");
        } else {
            ESP_LOGE(TAG, "ESP-NOW send error: %s",
                     esp_err_to_name(send_err));
        }

        const uint32_t interval_ms = fast_mode ? SEND_INTERVAL_FAST_MS
                                               : SEND_INTERVAL_NORMAL_MS;
        const uint32_t wait_ms = window_ok ? (interval_ms - MEASUREMENT_WINDOW_MS)
                                           : interval_ms;
        delay_ms_feeding_wdt(wait_ms);
    }
}
