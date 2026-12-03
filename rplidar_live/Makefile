CXX := clang++
PLATFORM := $(shell uname -s)
SDK_ROOT := vendor/rplidar_sdk
SDK_LIB := $(SDK_ROOT)/output/$(PLATFORM)/Release/libsl_lidar_sdk.a

.PHONY: all sdk clean
all: sdk
	@mkdir -p bin
	$(CXX) -std=c++11 -O2 -Wall -Wextra -I$(SDK_ROOT)/sdk/include src/lidar_stream.cpp $(SDK_LIB) -lpthread -o bin/lidar_stream

sdk:
	$(MAKE) -C $(SDK_ROOT)/sdk -j4

clean:
	rm -f bin/lidar_stream
	$(MAKE) -C $(SDK_ROOT)/sdk clean
