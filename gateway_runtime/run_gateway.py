"""Запуск шлюза GOOSE → OPC UA: python run_gateway.py --config examples/example_gateway.json"""
import sys

from goose_gateway.app import main

if __name__ == "__main__":
    sys.exit(main())
