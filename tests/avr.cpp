#include <algorithm>
#include <avr_adc.h>
#include <avr_eeprom.h>
#include <avr_ioport.h>
#include <avr_twi.h>
#include <avr_uart.h>
#include <cassert>
#include <cstring>
#include <iostream>
#include <sim_avr.h>
#include <sim_elf.h>
#include <string>

static avr_t *cpu;
static uint8_t rtc[256] = {0, 0, 0, 0, 0, 0, 1, 0, 1, 0x26};
static bool online = true;
static uint16_t minStack = UINT16_MAX;
static uint16_t clockAddress;
static void twi(avr_irq_t *, uint32_t value, void *) {
  if (!online)
    return;
  avr_twi_msg_irq_t message{};
  message.u.v = value;
  auto m = message.u.twi;
  static bool address;
  static uint8_t reg;
  auto *input = avr_io_getirq(cpu, AVR_IOCTL_TWI_GETIRQ(0), TWI_IRQ_INPUT);
  if ((m.addr & 0xfe) != 0xd0)
    return;
  if (m.msg & TWI_COND_START)
    address = true;
  if (m.msg & TWI_COND_WRITE) {
    if (address)
      reg = m.data;
    else
      rtc[reg++] = m.data;
    address = false;
  }
  if (m.msg & (TWI_COND_START | TWI_COND_WRITE))
    avr_raise_irq(input, avr_twi_irq_msg(TWI_COND_ACK, m.addr, 1));
  if (m.msg & TWI_COND_READ)
    avr_raise_irq(input, avr_twi_irq_msg(TWI_COND_READ, m.addr, rtc[reg++]));
}
static bool complete;
static void output(avr_irq_t *, uint32_t value, void *) {
  if (value == '\n')
    complete = true;
  std::cout.put(char(value));
}
static void step() {
  int state = avr_run(cpu);
  assert(state != cpu_Crashed && state != cpu_Done);
  uint16_t sp = cpu->data[R_SPL] | cpu->data[R_SPH] << 8;
  if (sp)
    minStack = std::min(minStack, sp);
}
static void run(uint32_t ms) {
  auto end = cpu->cycle + ms * 8000ULL;
  while (cpu->cycle < end)
    step();
}
static void line() {
  complete = false;
  auto end = cpu->cycle + 88000000;
  while (!complete && cpu->cycle < end)
    step();
  assert(complete);
}
int main(int argc, char **argv) {
  assert(argc == 2);
  elf_firmware_t firmware{};
  assert(!elf_read_firmware(argv[1], &firmware));
  cpu = avr_make_mcu_by_name("atmega328p");
  avr_init(cpu);
  avr_load_firmware(cpu, &firmware);
  cpu->frequency = 8000000;
  cpu->vcc = cpu->avcc = cpu->aref = 3300;
  for (uint32_t j = 0; j < firmware.symbolcount; ++j)
    if (!strcmp(firmware.symbol[j]->symbol, "timer0_millis"))
      clockAddress = firmware.symbol[j]->addr;
  assert(clockAddress);
  uint32_t flags = 0;
  avr_ioctl(cpu, AVR_IOCTL_UART_SET_FLAGS('0'), &flags);
  avr_irq_register_notify(
      avr_io_getirq(cpu, AVR_IOCTL_UART_GETIRQ('0'), UART_IRQ_OUTPUT), output,
      nullptr);
  avr_irq_register_notify(
      avr_io_getirq(cpu, AVR_IOCTL_TWI_GETIRQ(0), TWI_IRQ_OUTPUT), twi,
      nullptr);
  auto *input = avr_io_getirq(cpu, AVR_IOCTL_UART_GETIRQ('0'), UART_IRQ_INPUT);
  auto *alarm = avr_io_getirq(cpu, AVR_IOCTL_IOPORT_GETIRQ('D'), 2);
  auto *button = avr_io_getirq(cpu, AVR_IOCTL_IOPORT_GETIRQ('D'), 3);
  avr_raise_irq(button, 1);
  avr_raise_irq(alarm, 1);
  avr_raise_irq(avr_io_getirq(cpu, AVR_IOCTL_ADC_GETIRQ, ADC_IRQ_ADC6), 1450);
  avr_raise_irq(avr_io_getirq(cpu, AVR_IOCTL_ADC_GETIRQ, ADC_IRQ_ADC7), 600);
  uint8_t initial[1024];
  avr_eeprom_desc_t snapshot{initial, 0, sizeof(initial)};
  avr_ioctl(cpu, AVR_IOCTL_EEPROM_GET, &snapshot);
  line();
  line();
  std::string cmd;
  while (std::getline(std::cin, cmd)) {
    if (cmd == "offline")
      online = false;
    else if (cmd == "low")
      avr_raise_irq(avr_io_getirq(cpu, AVR_IOCTL_ADC_GETIRQ, ADC_IRQ_ADC6),
                    1000);
    else if (cmd == "button") {
      avr_raise_irq(button, 0);
      run(5);
      avr_raise_irq(button, 1);
      run(5);
    } else if (cmd == "clock")
      rtc[4] = 0x30;
    else if (cmd == "alarm") {
      avr_raise_irq(alarm, 0);
      run(10);
      avr_raise_irq(alarm, 1);
    } else if (cmd == "reset") {
      avr_reset(cpu);
      line();
      line();
    } else if (cmd == "stall") {
      cpu->flash[cpu->flashend - 1] = 0xff;
      cpu->flash[cpu->flashend] = 0xcf;
      run(10);
      auto limit = cpu->cycle + 8000;
      while (!cpu->sreg[S_I] && cpu->cycle < limit)
        step();
      assert(cpu->sreg[S_I]);
      cpu->pc = cpu->flashend - 1;
      line();
      line();
    } else if (cmd.rfind("advance ", 0) == 0) {
      uint32_t now;
      memcpy(&now, cpu->data + clockAddress, 4);
      now += std::stoul(cmd.substr(8));
      memcpy(cpu->data + clockAddress, &now, 4);
      run(10);
    } else if (cmd == "check-eeprom") {
      uint8_t current[sizeof(initial)];
      avr_eeprom_desc_t ee{current, 0, sizeof(current)};
      avr_ioctl(cpu, AVR_IOCTL_EEPROM_GET, &ee);
      assert(!memcmp(initial, current, sizeof(initial)));
    } else if (cmd.rfind("eeprom ", 0) == 0) {
      uint8_t buf[1024];
      size_t len = (cmd.size() - 7) / 2;
      assert(len <= sizeof(buf));
      for (size_t j = 0; j < len; j++)
        buf[j] = std::stoul(cmd.substr(7 + 2 * j, 2), nullptr, 16);
      avr_eeprom_desc_t ee{buf, 0, uint32_t(len)};
      avr_ioctl(cpu, AVR_IOCTL_EEPROM_SET, &ee);
    } else {
      for (char c : cmd + '\r') {
        avr_raise_irq(input, c);
        run(2);
      }
      line();
    }
  }
  std::cerr << "Minimum stack pointer: " << minStack << "\n";
  avr_terminate(cpu);
}
