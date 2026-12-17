import serial
import time
import os
import sys
import configparser


class TritonControl:

    def __init__(self, serial_port='/dev/ttyTHS0', serial_baud=115200, timeout=1, set_clock=True):
        self.serial_port = serial_port
        self.serial_baud=serial_baud
        self.timeout = timeout
        self.set_clock = set_clock
        self.system_clock_set = False
        self.serial_port_open = False
        self.log_data = {}
        self.last_line = ""

        # try to open the serial port
        try:
            self.serial_control = serial.Serial(self.serial_port, self.serial_baud, timeout=self.timeout)
            self.serial_port_open = True
        except Exception as e:
            print(e)
            print("Error opening port")
            self.serial_port_open = False


    def parse_line(self, line, set_clock=False):

        tokens = line.split(",")
        if len(tokens) == 16:
            self.log_data = {}
            self.log_data['temp'] = float(tokens[2])
            self.log_data['humidity'] = float(tokens[4])

            if self.set_clock and not self.system_clock_set:
                # parse time from controller RTC and set system
                # eg: 2021-10-22 19:38:11.198
                time_string = tokens[1]
                os.system('sudo timedatectl set-time "' + time_string + '"')
                self.system_clock_set = True

            return self.log_data

        else:

            return None

    def readline(self):

        if self.serial_port_open:
            if self.serial_control.in_waiting == 0:
                return
            # read all of the latest lines
            line = self.serial_control.readline()
            most_recent_line = line
            while self.serial_control.in_waiting > 0:
                most_recent_line = self.serial_control.readline()
                line += most_recent_line
            self.last_line = line.decode()
            log_data = self.parse_line(most_recent_line.decode()) # only parse most recent line

    def send_command(self, command):
        if self.serial_port_open:
            cmd = '!'
            self.serial_control.write(cmd.encode())
            time.sleep(0.05)
            cmd = command + '\r\n'
            self.serial_control.write(cmd.encode())
            time.sleep(0.05)
            cmd = '!'
            self.serial_control.write(cmd.encode())
            time.sleep(0.05)

    def send_config_command(self, config_name, config_value):
        if self.serial_port_open:
            cmd = '!'
            self.serial_control.write(cmd.encode())
            time.sleep(0.05)
            cmd = 'cfg,' + config_name + ',' + str(int(config_value)) + '\r\n'
            self.serial_control.write(cmd.encode())
            time.sleep(0.05)
            cmd = '!'
            self.serial_control.write(cmd.encode())
            time.sleep(0.05)

    def set_framerate(self, framerate):
        self.send_config_command('framerate',framerate)

    def set_flash_duration(self, duration):
        self.send_config_command('flashdur',duration)

    def trig_enable(self):
        self.send_command('trigenable')

    def trig_disable(self):
        self.send_command('trigdisable')

    def boost_enable(self):
        self.send_command('boostenable')

    def boost_disable(self):
        self.send_command('boostdisable')


if __name__=="__main__":
    tc = TritonControl()
    tc.readline()
    print(tc.last_line)
    tc.set_framerate(20)
    tc.trig_enable()
    time.sleep(10)
    tc.trig_disable()
    tc.set_framerate(10)
    tc.readline()
    print(tc.last_line)
