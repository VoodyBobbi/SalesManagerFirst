"""SALES MANAGER FIRST desktop entry point."""
import sys

if __name__ == '__main__':
    if len(sys.argv) == 3 and sys.argv[1] == '--smoke-test':
        from sales_manager.core.smoke import smoke
        smoke(sys.argv[2])
    elif len(sys.argv) >= 3 and sys.argv[1] == '--market-smoke-test':
        from sales_manager.core.smoke import market_smoke
        market_smoke(sys.argv[2:])
    elif len(sys.argv) == 1:
        from sales_manager.ui.app import run
        sys.exit(run())
    else:
        print('Использование: SalesManagerFirst.exe [--smoke-test PATH | --market-smoke-test PATH ...]', file=sys.stderr)
        sys.exit(2)
