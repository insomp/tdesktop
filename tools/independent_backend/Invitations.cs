using System;
using System.Text.RegularExpressions;
using System.Windows;
using System.Windows.Automation;
using System.Windows.Controls;
using System.Windows.Input;
using System.Windows.Media;

internal static class Invitations
{
    private const string Title = "Desktop Chat";
    private static readonly Brush Ink = ColorBrush("#172534");
    private static readonly Brush Muted = ColorBrush("#526E83");
    private static readonly Brush Blue = ColorBrush("#157CBA");

    private static Brush ColorBrush(string value)
    {
        return (Brush)new BrushConverter().ConvertFromString(value);
    }

    [STAThread]
    private static int Main(string[] args)
    {
        try
        {
            if (args.Length != 1) return 2;
            if (args[0] == "confirm")
            {
                var choice = MessageBox.Show(
                    "Create two invitations for a new conversation?\n\n" +
                    "The private test server stores messages on the build VM. Use invented data only.",
                    Title, MessageBoxButton.YesNo, MessageBoxImage.Question, MessageBoxResult.No);
                return choice == MessageBoxResult.Yes ? 0 : 1;
            }
            if (args[0] != "codes" || !Console.IsInputRedirected) return 2;
            var codes = new[] { Console.ReadLine(), Console.ReadLine() };
            foreach (var code in codes)
            {
                if (code == null || !Regex.IsMatch(code, @"\A[A-Za-z0-9_-]{43}\z")) return 2;
            }
            if (codes[0] == codes[1]) return 2;
            ShowCodes(codes);
            return 0;
        }
        catch (Exception)
        {
            return 2;
        }
    }

    private static void ShowCodes(string[] codes)
    {
        var panel = new StackPanel { Margin = new Thickness(30, 26, 30, 28) };
        var window = new Window
        {
            Title = Title + " invitations",
            Width = 488,
            SizeToContent = SizeToContent.Height,
            WindowStartupLocation = WindowStartupLocation.CenterScreen,
            ResizeMode = ResizeMode.NoResize,
            Background = Brushes.White,
            FontFamily = new FontFamily("Segoe UI"),
            Foreground = Ink,
            Content = panel
        };
        panel.Children.Add(new TextBlock {
            Text = "Your two invitations", FontSize = 23, FontWeight = FontWeights.SemiBold
        });
        panel.Children.Add(new TextBlock {
            Text = "Give each person one code privately. Each code works once and expires in 24 hours. Use only test data.",
            TextWrapping = TextWrapping.Wrap, FontSize = 14, Foreground = Muted,
            Margin = new Thickness(0, 10, 0, 4)
        });

        var buttons = new Button[2];
        var copyRequest = 0;
        for (int i = 0; i < codes.Length; ++i)
        {
            var label = "Person " + (i + 1);
            panel.Children.Add(new TextBlock {
                Text = label, FontSize = 14, FontWeight = FontWeights.SemiBold,
                Margin = new Thickness(0, 18, 0, 6)
            });
            var field = new TextBox {
                Text = codes[i], IsReadOnly = true, FontFamily = new FontFamily("Consolas"),
                FontSize = 14, Padding = new Thickness(9, 9, 9, 9)
            };
            AutomationProperties.SetName(field, label + " invitation");
            field.GotKeyboardFocus += delegate { field.SelectAll(); };
            panel.Children.Add(field);
            var button = new Button {
                Content = "Copy code", Margin = new Thickness(0, 7, 0, 0),
                Height = 36, FontSize = 14, FontWeight = FontWeights.SemiBold,
                Background = Blue, Foreground = Brushes.White,
                BorderThickness = new Thickness(0), Cursor = Cursors.Hand
            };
            AutomationProperties.SetAutomationId(button, "CopyPerson" + (i + 1));
            buttons[i] = button;
            button.Click += async delegate {
                var request = ++copyRequest;
                foreach (var b in buttons) b.Content = "Copy code";
                for (int attempt = 0; attempt < 3; ++attempt)
                {
                    try
                    {
                        // A second clipboard open for readback can race other applications.
                        Clipboard.SetDataObject(field.Text, true);
                        button.Content = "Copied";
                        return;
                    }
                    catch (System.Runtime.InteropServices.COMException)
                    {
                        if (attempt == 2) break;
                    }
                    await System.Threading.Tasks.Task.Delay(80);
                    // A newer click takes priority over a pending retry.
                    if (request != copyRequest || !window.IsVisible) return;
                }
                field.Focus();
                field.SelectAll();
                button.Content = "Use Ctrl+C to copy";
            };
            panel.Children.Add(button);
        }
        window.PreviewKeyDown += (sender, args) => {
            if (args.Key == Key.Escape) window.Close();
        };
        window.ShowDialog();
    }
}
