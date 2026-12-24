#!/usr/bin/env python3
"""
Satori Neuron CLI - Interactive command-line interface for the wallet and the alias.
Provides commands to check balances and manage the wallet.
"""

import sys
import os
import codecs
import tty
import termios
from decimal import Decimal

# Save original file descriptors for console I/O
_original_stdout_fd = os.dup(1)
_original_stdin_fd = os.dup(0)

# Create file objects from the duplicated fds
_console_out = os.fdopen(os.dup(_original_stdout_fd), 'w', buffering=1)
_console_in = os.fdopen(os.dup(_original_stdin_fd), 'r', buffering=1)

def console_print(msg: str = ""):
    """Print to actual console."""
    _console_out.write(msg + "\n")
    _console_out.flush()


def console_write(msg: str):
    """Write to actual console without newline."""
    _console_out.write(msg)
    _console_out.flush()


def console_readline() -> str:
    """Read a line from console."""
    return _console_in.readline()


def console_password_input(prompt: str = "") -> str:
    """Read password input with asterisk masking."""
    console_write(prompt)

    # Use the original stdin fd for reading
    fd = _original_stdin_fd
    old_settings = termios.tcgetattr(fd)

    try:
        tty.setraw(fd)

        password = ""
        # A character outside ASCII comes as several bytes: decoded one byte
        # at a time each was dropped, and the password kept was not the one
        # typed (nor the one the web UI takes).
        decoder = codecs.getincrementaldecoder('utf-8')(errors='ignore')

        while True:
            # Read one byte; the decoder gives the character once it is whole
            ch = decoder.decode(os.read(fd, 1))

            if ch == '\r' or ch == '\n':  # Enter
                console_write('\r\n')
                break
            elif ch == '\x03':  # Ctrl+C
                console_write('\r\n')
                raise KeyboardInterrupt
            elif ch == '\x04':  # Ctrl+D
                console_write('\r\n')
                raise EOFError
            elif ch == '\x7f' or ch == '\x08':  # Backspace
                if len(password) > 0:
                    password = password[:-1]
                    # Erase last asterisk
                    console_write('\b \b')
            elif ch >= ' ':  # Printable character
                password += ch
                console_write('*')

        return password

    finally:
        termios.tcsetattr(fd, termios.TCSADRAIN, old_settings)


class NeuronCLI:
    """Interactive CLI for Satori Neuron."""

    def __init__(self, env: str = 'prod', runMode: str = 'worker'):
        self.env = env
        self.runMode = runMode
        self.wallet_manager = None
        self._wallet_password = None  # Store password in memory for session

    def check_wallet_file_exists(self) -> bool:
        """Check if the wallet's file exists (like web UI does)."""
        try:
            from satorineuron import config
            return os.path.exists(config.walletPath())
        except Exception:
            return False

    def prompt_wallet_setup_or_unlock(self) -> bool:
        """
        Prompt user to either create new wallet or unlock existing wallet.
        Returns True if successful, False otherwise.
        This matches the web UI behavior - passwords are NOT saved to config.
        """
        from satorineuron import config

        # Check if config password exists (backward compatibility)
        config_password = config.walletPassword()

        if not self.check_wallet_file_exists():
            # No wallet file - need to create new wallet
            console_print()
            console_print("=" * 60)
            console_print("  WALLET SETUP")
            console_print("=" * 60)
            console_print()
            console_print("No wallet found. Let's create a new one.")
            console_print()
            console_print("Create a secure password to protect your wallet.")
            console_print("This password encrypts your private keys and funds.")
            console_print()
            console_print("IMPORTANT: Save this password in a secure location!")
            console_print("If you lose this password, you will lose access to your wallet.")
            console_print("There is no way to recover a lost wallet password.")
            console_print()
            console_print("=" * 60)
            console_print()

            return self.setup_new_wallet()
        else:
            # Wallet file exists - need to unlock it
            console_print()
            console_print("=" * 60)
            console_print("  WALLET UNLOCK")
            console_print("=" * 60)
            console_print()

            # Try config password first (backward compatibility, like web UI)
            if config_password:
                console_print("Attempting to unlock wallet with config password...")
                if self.unlock_existing_wallet(config_password):
                    console_print("Wallet unlocked successfully!")
                    console_print()
                    return True
                else:
                    console_print("Config password failed. Please enter your password manually.")
                    console_print()

            console_print("Please enter your wallet password to unlock.")
            console_print("(Press Ctrl+C to exit)")
            console_print()
            console_print("=" * 60)
            console_print()

            # Prompt for password (unlimited attempts, like web UI)
            while True:
                password = console_password_input("Enter wallet password: ")

                if self.unlock_existing_wallet(password):
                    console_print()
                    console_print("Wallet unlocked successfully!")
                    console_print()
                    return True
                else:
                    console_print("Invalid password. Please try again.")
                    console_print()

    def setup_new_wallet(self) -> bool:
        """
        Create a new wallet with password (DO NOT save password to config).
        Matches web UI behavior.
        """
        while True:
            password1 = console_password_input("Enter new wallet password (min 4 characters): ")

            if len(password1) < 4:
                console_print("Password must be at least 4 characters. Please try again.")
                console_print()
                continue

            password2 = console_password_input("Confirm password: ")

            if password1 != password2:
                console_print("Passwords do not match. Please try again.")
                console_print()
                continue

            # Try to create the wallet using WalletManager
            try:
                from satorineuron.init.wallet import WalletManager

                wallet_manager = WalletManager.create()
                wallet = wallet_manager.openWallet(password=password1, create=True)

                if wallet and wallet.isDecrypted:
                    self._wallet_password = password1  # Store in memory for session
                    console_print()
                    console_print("Wallet created successfully!")
                    console_print()
                    console_print("REMINDER: Please save your password securely!")
                    console_print("         You will need it to access your wallet.")
                    console_print()
                    return True
                else:
                    console_print("Error creating wallet. Please try again.")
                    console_print()
                    return False
            except Exception as e:
                console_print(f"Error creating wallet: {e}")
                console_print()
                return False

    def unlock_existing_wallet(self, password: str) -> bool:
        """
        Unlock existing wallet with password.
        Returns True if successful, False otherwise.
        """
        try:
            from satorineuron.init.wallet import WalletManager

            wallet_manager = WalletManager.create()
            wallet = wallet_manager.openWallet(password=password, create=False)

            if wallet and wallet.isDecrypted:
                self._wallet_password = password  # Store in memory for session
                return True
            else:
                return False
        except Exception:
            return False


    def interactive_menu(self, title: str, options: list[dict]) -> int | None:
        """
        Display an interactive menu with arrow key navigation.

        Args:
            title: Menu title to display
            options: List of dicts with 'label' and 'action' keys
                     e.g., [{'label': 'Option 1', 'action': callable}, ...]

        Returns:
            Index of selected option, or None if cancelled
        """
        selected = 0

        # Use the original stdin fd for reading
        fd = _original_stdin_fd
        old_settings = termios.tcgetattr(fd)

        try:
            tty.setraw(fd)

            # Initial render
            console_write('\r\n')
            console_write(title + '\r\n')
            console_write("-" * len(title) + '\r\n')
            for i, option in enumerate(options):
                if i == selected:
                    console_write(f"  > \x1b[7m{option['label']}\x1b[0m\r\n")  # Highlighted
                else:
                    console_write(f"    {option['label']}\r\n")
            console_write('\r\n')
            console_write("(Use ↑/↓ arrows to navigate, Enter to select, Esc to cancel)\r\n")

            # Number of lines printed (title + separator + options + blank + help text)
            lines_printed = 2 + len(options) + 1 + 1

            while True:
                # Read one character
                ch = os.read(fd, 1).decode('utf-8', errors='ignore')

                if ch == '\r' or ch == '\n':  # Enter - select
                    # Clear menu
                    console_write(f'\x1b[{lines_printed}A')  # Move cursor up
                    for _ in range(lines_printed):
                        console_write('\x1b[2K\n')  # Clear line and move down
                    console_write(f'\x1b[{lines_printed}A')  # Move back up
                    return selected

                elif ch == '\x03':  # Ctrl+C - cancel
                    # Clear menu
                    console_write(f'\x1b[{lines_printed}A')
                    for _ in range(lines_printed):
                        console_write('\x1b[2K\n')
                    console_write(f'\x1b[{lines_printed}A')
                    raise KeyboardInterrupt

                elif ch == '\x1b':  # Escape sequence
                    seq1 = os.read(fd, 1).decode('utf-8', errors='ignore')
                    if seq1 == '[':
                        seq2 = os.read(fd, 1).decode('utf-8', errors='ignore')

                        old_selected = selected

                        if seq2 == 'A':  # Up arrow
                            selected = max(0, selected - 1)
                        elif seq2 == 'B':  # Down arrow
                            selected = min(len(options) - 1, selected + 1)

                        # If selection changed, redraw
                        if old_selected != selected:
                            # Move cursor back to start of menu and clear all lines atomically
                            console_write(f'\x1b[{lines_printed}A\r')

                            # Redraw menu - each line starts with carriage return to ensure leftmost position
                            console_write(f'\x1b[2K{title}\r\n')
                            console_write(f'\x1b[2K' + "-" * len(title) + '\r\n')
                            for i, option in enumerate(options):
                                if i == selected:
                                    console_write(f'\x1b[2K  > \x1b[7m{option["label"]}\x1b[0m\r\n')
                                else:
                                    console_write(f'\x1b[2K    {option["label"]}\r\n')
                            console_write('\x1b[2K\r\n')  # Clear blank line
                            console_write('\x1b[2K(Use ↑/↓ arrows to navigate, Enter to select, Esc to cancel)\r\n')

                    elif seq1 == '\x1b':  # Double escape (Esc key) - cancel
                        # Clear menu
                        console_write(f'\x1b[{lines_printed}A')
                        for _ in range(lines_printed):
                            console_write('\x1b[2K\n')
                        console_write(f'\x1b[{lines_printed}A')
                        return None

        except KeyboardInterrupt:
            return None
        finally:
            termios.tcsetattr(fd, termios.TCSADRAIN, old_settings)

    def get_alias_balance(self) -> str:
        """SATORI and ETH on Base of the alias: this neuron's, and the Satori
        contract's too when that is another (init/onchain_alias.py)."""
        if not self.wallet_manager:
            return "Wallet manager not initialized."
        try:
            alias = self.wallet_manager.alias
            if not alias:
                return "Alias not available."
            address = alias.ethAddress
            shown = [(None, address)]
            onchain = self.wallet_manager.onchainAlias
            if onchain and onchain.ethAddress != address:
                shown = [("This neuron's alias", address),
                         ("Satori contract's alias", onchain.ethAddress)]
        except Exception as e:
            return f"Error reading the alias: {e}"
        return self._base_balances("Alias Balance:", shown)

    def get_wallet_balance(self) -> str:
        """SATORI and ETH on Base of the wallet."""
        if not self.wallet_manager:
            return "Wallet manager not initialized."
        try:
            # Re-open wallet with stored password to ensure it's decrypted
            if self._wallet_password:
                wallet = self.wallet_manager.openWallet(password=self._wallet_password)
            else:
                wallet = self.wallet_manager.wallet

            if not wallet:
                return "Wallet not available.\nPlease create or unlock your wallet first."

            # The Base address comes from the key, so a locked wallet has none
            if not wallet.isDecrypted:
                return "Wallet is locked.\nPlease unlock your wallet first."
            address = wallet.ethAddress
        except Exception as e:
            return f"Error opening the wallet: {e}"
        return self._base_balances("Wallet Balance:", [(None, address)])

    def _base_balances(self, title: str, shown: list) -> str:
        """The balances on Base of each (name or None, address)."""
        console_print("Reading from Base...")
        console_print()
        lines = [title, "-" * 40]
        for name, address in shown:
            if name:
                lines.append(f"{name}:")
            lines.append(f"  Address: {address}")
            try:
                from satorineuron.base_claim import base_claimer
                claimer = base_claimer()
                satori = claimer.token_balance(address)
                eth = claimer.eth_balance(address)
                lines.append(f"  SATORI:  {self._from_wei(satori)}")
                lines.append(f"  ETH:     {self._from_wei(eth)}")
            except Exception as e:
                lines.append(f"  Could not read the balance from Base, try again in a moment. ({e})")
        return "\n".join(lines)

    @staticmethod
    def _from_wei(wei: int) -> str:
        """Wei as a whole number of coins, exact."""
        amount = f"{Decimal(wei).scaleb(-18):f}"
        return amount.rstrip('0').rstrip('.') if '.' in amount else amount

    def handle_command(self, user_input: str) -> str | None:
        """Process user commands and return response."""
        user_input = user_input.strip()

        if user_input == "/help":
            return """Satori Neuron CLI - Available Commands

Wallet & Alias:
  /balance       - Show the wallet's or the alias's balance (interactive menu)
  /wallet-status - Show wallet status

System:
  /clear         - Clear the screen
  /help          - Show this help message
  /exit          - Exit CLI"""

        elif user_input == "/balance":
            # Check if wallet manager exists
            if not self.wallet_manager:
                return "Wallet manager not initialized."

            # Interactive menu for balance
            options = [
                {'label': 'Alias Balance', 'action': 'alias'},
                {'label': 'Wallet Balance', 'action': 'wallet'},
                {'label': 'Back to Main Menu', 'action': 'back'}
            ]

            selected = self.interactive_menu("Balance Menu", options)

            if selected is None:
                return "Cancelled."

            # Execute the selected option
            action = options[selected]['action']
            if action == 'back':
                return None
            elif action == 'alias':
                return self.get_alias_balance()
            elif action == 'wallet':
                return self.get_wallet_balance()

        elif user_input == "/wallet-status":
            if not self.wallet_manager:
                return "Wallet manager not initialized."

            wallet = self.wallet_manager.wallet
            if wallet is None:
                return "Wallet: Not created"

            status_lines = [
                f"Base Address: {wallet.ethAddress if wallet.isDecrypted else 'unlock the wallet to see it'}",
                f"Decrypted: {wallet.isDecrypted}",
            ]
            return "\n".join(status_lines)

        elif user_input == "/clear":
            # ANSI escape code to clear screen and move cursor to top
            console_write("\033[2J\033[H")
            return "Satori Neuron CLI. Type /help for commands."

        elif user_input in ("/exit", "/quit"):
            return "EXIT_CLI"

        elif user_input.startswith("/"):
            return f"Unknown command: {user_input}. Type /help for available commands."

        else:
            return "Type /help for available commands."


    def show_main_menu(self) -> str | None:
        """Show interactive main menu and return selected action."""
        from satorineuron import VERSION
        # Clear screen and show logo
        console_write("\033[2J\033[H")
        console_print()
        console_print("           @@@@")
        console_print("      @@@@@@@@@@@@@@@@@")
        console_print("    @@@@@@@@@@@@@@@@@@@@@@@")
        console_print("  @@@@@@@@      @@@@@  @@@@@@")
        console_print(" @@@@@@@           @@@ @@@@@@")
        console_print("@@@@@@               @@@@@@@@@")
        console_print("@@@@@                  @@@@@@@")
        console_print("@@@@                    @@@@@@")
        console_print("@@@@                     @@@@@")
        console_print("@@@@           @         @@@@@")
        console_print("@@@@         @@@@@       @@@@@")
        console_print("@@@@@        @@@@@      @@@@@@")
        console_print(" @@@@@    @@@@@@@@@    @@@@@")
        console_print("  @@@@@@  @@@@@@@@@   @@@@@")
        console_print("   @@@@@@ @@@@@@@@@ @@@@@@")
        console_print("     @@@@@@@@@@@@@@@@@@@@")
        console_print("        @@@@@@@@@@@@@@")
        console_print()
        console_print(f"    Satori Neuron CLI - {VERSION}")
        console_print()

        options = [
            {'label': 'Check Balance', 'action': 'balance'},
            {'label': 'Wallet Status', 'action': 'wallet-status'},
            {'label': 'Clear Screen', 'action': 'clear'},
            {'label': 'Exit', 'action': 'exit'}
        ]

        selected = self.interactive_menu("Main Menu", options)

        if selected is None:
            return None

        return options[selected]['action']

    def run(self):
        """Run interactive CLI loop."""
        console_print()
        console_print("           @@@@")
        console_print("      @@@@@@@@@@@@@@@@@")
        console_print("    @@@@@@@@@@@@@@@@@@@@@@@")
        console_print("  @@@@@@@@      @@@@@  @@@@@@")
        console_print(" @@@@@@@           @@@ @@@@@@")
        console_print("@@@@@@               @@@@@@@@@")
        console_print("@@@@@                  @@@@@@@")
        console_print("@@@@                    @@@@@@")
        console_print("@@@@                     @@@@@")
        console_print("@@@@           @         @@@@@")
        console_print("@@@@         @@@@@       @@@@@")
        console_print("@@@@@        @@@@@      @@@@@@")
        console_print(" @@@@@    @@@@@@@@@    @@@@@")
        console_print("  @@@@@@  @@@@@@@@@   @@@@@")
        console_print("   @@@@@@ @@@@@@@@@ @@@@@@")
        console_print("     @@@@@@@@@@@@@@@@@@@@")
        console_print("        @@@@@@@@@@@@@@")
        from satorineuron import VERSION
        console_print()
        console_print("    Satori Neuron CLI")
        console_print(f"    Wallet Manager - {VERSION}")
        console_print()

        # Prompt for wallet setup or unlock (matches web UI behavior)
        try:
            if not self.prompt_wallet_setup_or_unlock():
                console_print("Wallet access required. Exiting.")
                return
        except (KeyboardInterrupt, EOFError):
            console_print()
            console_print("Exiting...")
            return

        # Initialize wallet manager after wallet is unlocked
        try:
            from satorineuron.init.wallet import WalletManager
            self.wallet_manager = WalletManager.create()

            # Unlock wallet with stored password
            if self._wallet_password:
                wallet = self.wallet_manager.openWallet(password=self._wallet_password)
                if wallet and hasattr(wallet, 'isDecrypted') and wallet.isDecrypted:
                    console_print()  # Just add blank line after wallet unlock
                else:
                    console_print("Warning: Could not unlock wallet in wallet manager.")
                    console_print()
        except Exception as e:
            console_print(f"Error initializing wallet manager: {e}")
            console_print("Exiting.")
            return

        while True:
            try:
                # Show interactive main menu
                action = self.show_main_menu()

                if action is None:
                    continue

                if action == 'exit':
                    console_print("Goodbye!")
                    break

                # Execute the selected action
                if action == 'balance':
                    response = self.handle_command("/balance")
                elif action == 'wallet-status':
                    response = self.handle_command("/wallet-status")
                elif action == 'clear':
                    response = self.handle_command("/clear")
                    continue  # Don't print response for clear
                else:
                    response = "Unknown action"

                if response:
                    console_print(response)
                    console_print()
                    console_print("Press Enter to continue...")
                    console_readline()

            except KeyboardInterrupt:
                console_print("\nGoodbye!")
                break
            except EOFError:
                console_print("\nGoodbye!")
                break


if __name__ == "__main__":
    cli = NeuronCLI(env=os.environ.get('SATORI_ENV', 'prod'), runMode='worker')
    cli.run()
