.PHONY: help quickstart init configure auth start stop restart refresh status logs doctor uninstall tray-enable tray-disable

help:
	@echo "Targets:"
	@echo "  make quickstart   # guided setup"
	@echo "  make init         # init venv/config/service"
	@echo "  make configure    # write credentials config"
	@echo "  make auth         # run interactive 2FA bootstrap"
	@echo "  make start|stop|restart|refresh|status|logs|doctor|uninstall"
	@echo "  make tray-enable  # show the status icon in the menu bar"
	@echo "  make tray-disable # stop showing it"

quickstart:
	./icloudctl quickstart

init:
	./icloudctl init

configure:
	./icloudctl configure

auth:
	./icloudctl auth

start:
	./icloudctl start

stop:
	./icloudctl stop

restart:
	./icloudctl restart

refresh:
	./icloudctl refresh

status:
	./icloudctl status

logs:
	./icloudctl logs

doctor:
	./icloudctl doctor

uninstall:
	./icloudctl uninstall

tray-enable:
	./icloudctl tray enable

tray-disable:
	./icloudctl tray disable
